#!/usr/bin/env python3
import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch
import weekly_report as w
from configure_timer import render_timer


class TimerTests(unittest.TestCase):
    def test_configured_timezone_in_generated_timer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "config.json"
            output = root / "kuma-weekly.timer"
            config.write_text(json.dumps({"timezone": "America/Los_Angeles"}))
            subprocess.run([sys.executable, str(Path(__file__).with_name("configure_timer.py")),
                            "--config", str(config), "--output", str(output)], check=True,
                           capture_output=True)
            timer = output.read_text()
            self.assertIn("OnCalendar=Sun *-*-* 00:00:00 America/Los_Angeles", timer)
            self.assertNotIn("@TIMEZONE@", timer)
            self.assertIn("Persistent=true", timer)

    def test_default_and_invalid_timezones(self):
        template = "OnCalendar=Sun *-*-* 00:00:00 @TIMEZONE@\n"
        self.assertIn("America/New_York", render_timer({}, template))
        for timezone_name in ("Invalid/Timezone", "UTC\nUnit=other.service", "", None):
            with self.subTest(timezone=timezone_name), self.assertRaises((ValueError, KeyError)):
                render_timer({"timezone": timezone_name}, template)

class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.db=self.root/"kuma.db"
        self.out=self.root/"reports"
        self.cfg_path=self.root/"config.json"
        self.cfg_path.write_text(json.dumps({"database":str(self.db),"output_dir":str(self.out)}))
        self.cfg=w.load_config(self.cfg_path)
        # Use a fixed date so the test is independent of current day.
        self.now=datetime(2026,12,18,tzinfo=timezone.utc)
        self.p=w.period(self.cfg,date(2026,12,6),self.now)
        self.prior=w.period(self.cfg,date(2026,11,29),self.now)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executescript("""
                CREATE TABLE monitor(id INTEGER PRIMARY KEY,name TEXT,type TEXT,active INTEGER);
                CREATE TABLE tag(id INTEGER PRIMARY KEY,name TEXT);
                CREATE TABLE monitor_tag(monitor_id INTEGER,tag_id INTEGER,value TEXT);
                CREATE TABLE stat_hourly(monitor_id INTEGER,timestamp INTEGER,up INTEGER,down INTEGER,ping REAL,ping_min REAL,ping_max REAL);
                INSERT INTO monitor VALUES (1,'Checkout','http',1),(2,'Payments','http',1),(3,'=missing','http',1),(4,'Group','group',1),(5,'Paused','http',0);
                INSERT INTO tag VALUES (1,'Retail'),(2,'Payments');
                INSERT INTO monitor_tag VALUES (1,1,''),(1,2,''),(1,2,'duplicate'),(2,2,'');
            """)
            for p in (self.prior,self.p):
                for ts in range(p["a"],p["b"],3600):
                    # IDs 1 & 2 have tenfold different check frequency.
                    c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(1,ts,100,0,20,10,40))
                    c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(2,ts,9 if p==self.p else 8,1 if p==self.p else 2,80,60,100))
                    c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(4,ts,0,100,0,0,0))
            # end boundary belongs to next week; paused has one bucket in week.
            c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(1,self.p["b"],0,100,0,0,0))
            c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(5,self.p["a"],1,1,90,90,90))
    def rows(self):
        m,stats=w.read_source(self.cfg,[self.prior,self.p])
        return w.make_rows(self.cfg,self.p,m,stats[self.p["start"]]),w.make_rows(self.cfg,self.prior,m,stats[self.prior["start"]])
    def test_neutral_defaults_and_legacy_title(self):
        self.assertEqual(self.cfg["title"], "Weekly Uptime Report")
        rows, prev = self.rows()
        w.compare(rows, {r["key"]: r for r in prev}, "Saved prior report")
        body, plain, _ = w.render(self.cfg, self.p, rows)
        self.assertNotIn("<img", body)
        self.assertTrue(plain.startswith("Weekly Uptime Report\n"))
        cfg = json.loads(self.cfg_path.read_text())
        cfg["title"] = "Existing Custom Report"
        self.cfg_path.write_text(json.dumps(cfg))
        loaded = w.load_config(self.cfg_path)
        self.assertEqual(loaded["title"], cfg["title"])
        self.assertIn(cfg["title"], w.render(loaded, self.p, rows)[0])

    def test_custom_branding_in_report_and_email(self):
        cfg = json.loads(self.cfg_path.read_text())
        cfg.update(title="Service Health", branding={
            "organization": 'Example <Operations> & Team',
            "logo_url": 'https://example.com/logo.png?a=1&b="test"',
            "accent_color": "#123abc",
            "footer": '<script>alert("test")</script>',
        }, smtp={"host": "smtp.example.test", "from": "uptime@example.test",
                 "to": ["it@example.test"], "tls": "starttls"})
        self.cfg_path.write_text(json.dumps(cfg))
        self.cfg = w.load_config(self.cfg_path)
        rows, prev = self.rows()
        w.compare(rows, {r["key"]: r for r in prev}, "Saved prior report")
        body, plain, _ = w.render(self.cfg, self.p, rows)
        self.assertIn("Example &lt;Operations&gt; &amp; Team", body)
        self.assertIn('color:#123abc', body)
        self.assertIn('src="https://example.com/logo.png?a=1&amp;b=&quot;test&quot;"', body)
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertTrue(plain.startswith(cfg["branding"]["organization"] + "\nService Health\n"))
        self.assertIn(cfg["branding"]["footer"], plain)
        args = Namespace(config=str(self.cfg_path), week_start="2026-12-06", no_email=False, resend=False)
        with patch.object(w.smtplib, "SMTP") as factory:
            factory.return_value.send_message.return_value = {}
            w.run(args)
            msg = factory.return_value.send_message.call_args.args[0]
            self.assertTrue(msg["Subject"].startswith("Service Health | "))
            self.assertIn("Example &lt;Operations&gt;", msg.get_body(preferencelist=("html",)).get_content())

    def test_invalid_branding(self):
        base = json.loads(self.cfg_path.read_text())
        for branding in (None, [], {"organization": 42}, {"footer": None},
                         {"accent_color": "red;display:none"},
                         {"logo_url": "javascript:alert(1)"},
                         {"logo_url": "/logo.png"},
                         {"logo_url": "https://user:password@example.com/logo.png"},
                         {"logo_url": "https://example.com/ logo.png"}):
            with self.subTest(branding=branding):
                self.cfg_path.write_text(json.dumps(dict(base, branding=branding)))
                with self.assertRaisesRegex(ValueError, "branding"):
                    w.load_config(self.cfg_path)
        self.cfg_path.write_text(json.dumps(dict(base, title="Report\nBcc: injected@example.test")))
        with self.assertRaisesRegex(ValueError, "title"):
            w.load_config(self.cfg_path)

    def test_calendar_dst(self):
        a=w.period(self.cfg,date(2026,3,8),self.now)
        b=w.period(self.cfg,date(2026,11,1),self.now)
        self.assertEqual(a["hours"],167)
        self.assertEqual(b["hours"],169)
        self.assertEqual(w.period(self.cfg,now=self.now)["start"],date(2026,12,6))
        with self.assertRaises(ValueError):
            w.period(self.cfg,date(2026,12,7),self.now)
        with self.assertRaises(ValueError):
            w.period(self.cfg,date(2026,12,20),self.now)
    def test_groups_and_no_data(self):
        rows,prev=self.rows()
        index={r["key"]:r for r in rows}
        self.assertEqual(index["monitor:1"]["uptime_pct"],100)
        self.assertEqual(index["monitor:2"]["uptime_pct"],90)
        self.assertIsNone(index["monitor:3"]["uptime_pct"])
        self.assertEqual(index["monitor:3"]["quality"],"NO DATA")
        self.assertEqual(index["monitor:5"]["quality"],"PARTIAL")
        self.assertNotIn("monitor:4",index)
        self.assertEqual(index["tag:2"]["monitor_count"],2)
        self.assertEqual(index["tag:2"]["uptime_pct"],95)
        self.assertEqual(index["overall"]["monitor_count"],4)
        self.assertEqual(index["overall"]["monitors_with_data"],3)
        self.assertAlmostEqual(index["overall"]["uptime_pct"],245/3)
        w.compare(rows,{r["key"]:r for r in prev},"Reconstructed using current tags")
        self.assertAlmostEqual(index["monitor:2"]["change_pp"],10)
        self.assertAlmostEqual(index["tag:2"]["change_pp"],5)
        self.assertIsNone(index["overall"]["change_pp"])
        self.assertEqual(index["monitor:1"]["hours_with_data"],168)
        self.assertIn("'=missing",w.csv_bytes(rows).decode("utf-8-sig"))
        self.assertIn("Composite Uptime by Tag",w.render(self.cfg,self.p,rows)[0])

    def test_current_week_boundaries(self):
        now=datetime(2026,12,18,22,37,tzinfo=timezone.utc)
        p=w.period(self.cfg,now=now,current_week=True)
        self.assertEqual(p["start"],date(2026,12,13))
        self.assertEqual(p["b"],int(datetime(2026,12,18,22,tzinfo=timezone.utc).timestamp()))
        self.assertEqual(p["hours"],137)
        with self.assertRaisesRegex(ValueError,"No completed hourly"):
            w.period(self.cfg,now=datetime(2026,12,13,5,30,tzinfo=timezone.utc),current_week=True)
        dst=w.period(self.cfg,now=datetime(2026,3,9,4,tzinfo=timezone.utc),current_week=True)
        self.assertEqual(dst["hours"],23)

    def test_current_week_send_is_separate(self):
        p=w.period(self.cfg,now=datetime(2026,12,18,22,37,tzinfo=timezone.utc),current_week=True)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(1,p["b"]-3600,10,0,20,10,40))
            c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(1,p["b"],0,999,20,10,40))
        args=Namespace(config=str(self.cfg_path),week_start=None,current_week=True,no_email=False,resend=False)
        original_period=w.period
        def fixed_period(cfg,start=None,now=None,current_week=False):
            return p if current_week else original_period(cfg,start,now)
        with patch.object(w,"period",side_effect=fixed_period), patch.object(w,"send_email") as smtp:
            w.run(args)
            sent=smtp.call_args.args
            self.assertIn("Week to date:",sent[5])
            self.assertIn("2026-12-18 17:00 EST",sent[5])
            monitor=next(r for r in sent[2] if r["key"]=="monitor:1")
            self.assertEqual(monitor["down_checks"],100)  # Seeded Sunday bucket only.
            self.assertIsNone(monitor["change_pp"])
            self.assertIn("Week to date",monitor["comparison_basis"])
            w.run(args)
            smtp.assert_called_once()
        self.assertTrue((self.out/"week_to_date_2026-12-13.sent").exists())
        self.assertFalse((self.out/"weekly_2026-12-13.sent").exists())
        self.assertFalse((self.out/"history.csv").exists())
        with patch.object(w,"send_email"):
            args.current_week=False
            args.week_start="2026-12-13"
            future=datetime(2026,12,21,tzinfo=timezone.utc)
            with patch.object(w,"period",side_effect=lambda cfg,start=None,**kw: original_period(cfg,start,now=future,**kw)):
                w.run(args)
        self.assertTrue((self.out/"weekly_2026-12-13.sent").exists())
        self.assertTrue((self.out/"history.csv").exists())
    def test_check_weighted_and_tag_values(self):
        self.cfg.update(composite_method="check_weighted",tag_grouping="name_value")
        rows,_=self.rows()
        index={r["key"]:r for r in rows}
        self.assertAlmostEqual(index['tag:2:""']["uptime_pct"],100*109/110)
        self.assertEqual(index['tag:2:"duplicate"']["monitor_count"],1)

    def test_email_layout_sla_and_equal_tag_overall(self):
        self.cfg.update(kuma_url='https://kuma.example.test/dashboard?a=1&b=2',target_pct=90)
        rows,prev=self.rows()
        index={r["key"]:r for r in rows}
        self.assertEqual(index["monitor:2"]["target_status"],"Meets SLA")
        self.assertEqual(index["monitor:5"]["target_status"],"Needs Review")
        self.assertEqual(index["monitor:3"]["target_status"],"N/A")
        self.assertEqual(index["tag:2"]["target_status"],"Meets SLA")
        self.assertEqual(index["tag:untagged"]["target_status"],"SLA Not Met")
        self.assertEqual(index["overall"]["target_status"],"SLA Not Met")
        tags=[r for r in rows if r["scope"]=="tag" and r["uptime_pct"] is not None]
        self.assertAlmostEqual(rows[0]["uptime_pct"],sum(r["uptime_pct"] for r in tags)/len(tags))
        w.compare(rows,{r["key"]:r for r in prev},"Saved prior report")
        body,plain,range_text=w.render(self.cfg,self.p,rows)
        for removed in ("calendar hours","Hour coverage","Up checks","Down checks","WoW (pp)","Source:","(est.)"):
            self.assertNotIn(removed,body)
            self.assertNotIn(removed,plain)
        self.assertIn("Outage minutes",body)
        self.assertIn("Avg Latency (ms)",body)
        self.assertIn('href="https://kuma.example.test/dashboard?a=1&amp;b=2">Login to Uptime Kuma</a>',body)
        with patch.object(w,"send_message") as smtp:
            w.send_email(self.cfg,self.p,rows,body,plain,range_text,None)
            self.assertEqual(smtp.call_args.args[1]["Subject"],f"Weekly Uptime Report | {range_text}")
        old=dict(rows[0],composite_method="equal_monitor",quality="OK")
        rows[0]["quality"]="OK"
        w.compare([rows[0]],{"overall":old},"Saved prior report")
        self.assertEqual(rows[0]["comparison_basis"],"Membership/method changed")
        self.assertIsNone(rows[0]["change_pp"])

    def test_observed_outage_minutes_clipping_and_retention(self):
        p=dict(self.p,b=self.p["a"]+600)
        def stamp(offset):
            return datetime.fromtimestamp(p["a"]+offset,timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("CREATE TABLE heartbeat(monitor_id INTEGER,time TEXT,status INTEGER);")
            conn.executemany("INSERT INTO heartbeat VALUES (1,?,?)",
                             [(stamp(offset),status) for offset,status in
                              ((-60,0),(120,1),(300,2),(360,3),(420,0),(660,1))])
        with closing(w.connect_readonly(self.db)) as conn:
            self.assertAlmostEqual(w.read_outage_minutes(conn,1,p),6)
            self.assertIsNone(w.read_outage_minutes(conn,2,p))
            self.assertIsNone(w.read_outage_minutes(conn,1,dict(p,a=p["a"]-120)))
            self.assertIsNone(w.read_outage_minutes(conn,1,dict(p,b=p["b"]+120)))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO heartbeat VALUES (1,?,1)",(stamp(0),))
        with closing(w.connect_readonly(self.db)) as conn:
            self.assertAlmostEqual(w.read_outage_minutes(conn,1,p),4)

    def test_uptime_method_validation(self):
        self.assertEqual(self.cfg["uptime_method"],"check_ratio")
        base=json.loads(self.cfg_path.read_text())
        self.cfg_path.write_text(json.dumps(dict(base,uptime_method="heartbeat_time")))
        self.assertEqual(w.load_config(self.cfg_path)["uptime_method"],"heartbeat_time")
        for value in ("time",None,1):
            with self.subTest(value=value):
                self.cfg_path.write_text(json.dumps(dict(base,uptime_method=value)))
                with self.assertRaisesRegex(ValueError,"uptime_method"):
                    w.load_config(self.cfg_path)

    def test_heartbeat_time_seconds_offline_hours_and_open_end(self):
        p=dict(self.p,b=self.p["a"]+600)
        def stamp(offset):
            return datetime.fromtimestamp(p["a"]+offset,timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("CREATE TABLE heartbeat(monitor_id INTEGER,time TEXT,status INTEGER);")
            conn.executemany("INSERT INTO heartbeat VALUES (1,?,?)",
                             [(stamp(offset),status) for offset,status in
                              ((-60,0),(120,1),(300,2),(360,3),(420,0),(660,1))])
        with closing(w.connect_readonly(self.db)) as conn:
            self.assertEqual(w.read_heartbeat_time(conn,1,p),
                             dict(down=300,up=180,pending=60,maintenance=60,retained=True))
            # The final UP holds to the period end, however far away; no later beat needed.
            three=dict(p,b=p["a"]+3*3600)
            self.assertEqual(w.read_heartbeat_time(conn,1,three)["up"],180+3*3600-660)
            # Hours without stat_hourly checks (Kuma offline) are unobserved.
            hours={p["a"],p["a"]+7200}
            self.assertEqual(w.read_heartbeat_time(conn,1,three,hours),
                             dict(down=120+240,up=180+3600-660+3600,pending=60,maintenance=60,retained=True))
            self.assertFalse(w.read_heartbeat_time(conn,1,dict(p,a=p["a"]-120))["retained"])
            self.assertIsNone(w.read_heartbeat_time(conn,2,p))

    def test_heartbeat_time_rows_exclude_pending(self):
        self.cfg["uptime_method"]="heartbeat_time"
        def stamp(ts):
            return datetime.fromtimestamp(ts,timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")
        a=self.p["a"]
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("CREATE TABLE heartbeat(monitor_id INTEGER,time TEXT,status INTEGER);")
            conn.executemany("INSERT INTO heartbeat VALUES (1,?,?)",
                             [(stamp(self.prior["a"]-60),1),(stamp(a+3600),2),
                              (stamp(a+7200),0),(stamp(a+10800),1)])
        rows,prev=self.rows()
        index={r["key"]:r for r in rows}
        monitor=index["monitor:1"]
        self.assertAlmostEqual(monitor["uptime_pct"],100*166/167)
        self.assertAlmostEqual(monitor["outage_minutes"],60)
        self.assertEqual(monitor["quality"],"OK")
        self.assertEqual(monitor["composite_method"],"heartbeat_time")
        self.assertEqual(index["monitor:2"]["quality"],"NO DATA")  # No heartbeats.
        self.assertEqual(index["tag:1"]["composite_method"],"equal_monitor+heartbeat_time")
        self.assertIn("equal_tag:equal_monitor+heartbeat_time:",rows[0]["composite_method"])
        w.compare(rows,{r["key"]:r for r in prev},"Reconstructed using current tags")
        self.assertAlmostEqual(monitor["change_pp"],100*166/167-100)
        self.assertIn(w.HEARTBEAT_TIME_NOTE,w.render(self.cfg,self.p,rows)[1])
        # Saved check_ratio reports are never compared with heartbeat_time rows.
        self.cfg["uptime_method"]="check_ratio"
        old,_=self.rows()
        w.compare(rows,{r["key"]:r for r in old},"Saved prior report")
        self.assertEqual(monitor["comparison_basis"],"Membership/method changed")
        self.assertEqual(index["tag:1"]["comparison_basis"],"Membership/method changed")
        # Without a heartbeat before the week starts, the time before the first
        # heartbeat is unobserved: PARTIAL, and outage minutes are N/A.
        self.cfg["uptime_method"]="heartbeat_time"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO heartbeat VALUES (2,?,1)",(stamp(a+3600),))
        rows,_=self.rows()
        payments=next(r for r in rows if r["key"]=="monitor:2")
        self.assertEqual(payments["uptime_pct"],100)
        self.assertEqual(payments["quality"],"PARTIAL")
        self.assertIsNone(payments["outage_minutes"])

    def test_heartbeat_time_on_thinned_kuma_history(self):
        # Kuma keeps only status changes for older history and every beat for the
        # last day. Retries that recovered leave no beat behind, so they count as UP.
        self.cfg["uptime_method"]="heartbeat_time"
        def stamp(ts):
            return datetime.fromtimestamp(ts,timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")
        a,b=self.p["a"],self.p["b"]
        beats=[(a-86400,1),(a+86400,0),(a+86400+900,1)]  # One 15-minute DOWN on day 2.
        recent=b-86400
        beats+=[(t,1) for t in range(recent,b,60)]
        beats[-120:-110]=[(t,2) for t,_ in beats[-120:-110]]  # 10 minutes of PENDING.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("CREATE TABLE heartbeat(monitor_id INTEGER,time TEXT,status INTEGER);")
            conn.executemany("INSERT INTO heartbeat VALUES (1,?,?)",[(stamp(t),s) for t,s in beats])
        rows,_=self.rows()
        monitor=next(r for r in rows if r["key"]=="monitor:1")
        week=b-a
        self.assertAlmostEqual(monitor["outage_minutes"],15)
        self.assertAlmostEqual(monitor["uptime_pct"],100*(week-900-600)/(week-600))
        self.assertEqual(monitor["quality"],"OK")

    def test_heartbeat_time_requires_heartbeat_table(self):
        self.cfg["uptime_method"]="heartbeat_time"
        with self.assertRaisesRegex(ValueError,"heartbeat"):
            self.rows()

    def test_outage_totals_count_multitag_monitors_once_overall(self):
        monitors,stats=w.read_source(self.cfg,[self.p])
        for mid,m in monitors.items():
            m["outage_minutes"]={self.p["start"]:float(mid)}
        rows=w.make_rows(self.cfg,self.p,monitors,stats[self.p["start"]])
        self.assertEqual(rows[0]["outage_minutes"],11)
        self.assertEqual(next(r for r in rows if r["key"]=="tag:2")["outage_minutes"],3)

    def test_invalid_login_url(self):
        cfg=json.loads(self.cfg_path.read_text())
        for url in (None,42,"javascript:alert(1)","/dashboard","https://user:pass@example.test", "https://example.test/a b"):
            self.cfg_path.write_text(json.dumps(dict(cfg,kuma_url=url)))
            with self.subTest(url=url),self.assertRaisesRegex(ValueError,"kuma_url"):
                w.load_config(self.cfg_path)
    def test_ro_and_history(self):
        conn=w.connect_readonly(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM monitor")
        finally:
            conn.close()
        args=Namespace(config=str(self.cfg_path),week_start="2026-11-29",no_email=True,resend=False)
        with patch.object(w,"send_email") as smtp:
            w.run(args)
            args.week_start="2026-12-06"
            w.run(args)
            w.run(args)
            smtp.assert_not_called()
        with (self.out/"history.csv").open(encoding="utf-8-sig") as f:
            rows=list(csv.DictReader(f))
        self.assertEqual(len([r for r in rows if r["key"]=="monitor:1"]),2)
        row=next(r for r in rows if r["key"]=="monitor:2" and r["week_start"]=="2026-12-06")
        self.assertEqual(row["comparison_basis"],"Saved prior report")
        self.assertEqual(float(row["change_pp"]),10)
    def test_duplicate_detection(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO stat_hourly VALUES (?,?,?,?,?,?,?)",(1,self.p["a"],100,0,20,10,40))
        with self.assertRaisesRegex(ValueError,"Duplicate"):
            self.rows()
    def test_smtp_message_and_marker(self):
        cfg=json.loads(self.cfg_path.read_text())
        cfg["smtp"]={"host":"smtp.example.test","from":"uptime@example.test","to":["it@example.test"],"tls":"starttls"}
        self.cfg_path.write_text(json.dumps(cfg))
        args=Namespace(config=str(self.cfg_path),week_start="2026-12-06",no_email=False,resend=False)
        with patch.object(w.smtplib,"SMTP") as factory:
            server=factory.return_value
            server.send_message.return_value={}
            w.run(args)
            message=server.send_message.call_args.args[0]
            self.assertTrue(message["Subject"].startswith("Weekly Uptime Report | "))
            self.assertEqual(len(list(message.iter_attachments())),0)
            for kind in ("html", "plain"):
                self.assertNotIn("attached CSV",message.get_body(preferencelist=(kind,)).get_content())
            self.assertTrue((self.out/"weekly_2026-12-06.csv").exists())
            self.assertTrue((self.out/"history.csv").exists())
            server.starttls.assert_called_once()
            w.run(args)
            server.send_message.assert_called_once()
            self.assertTrue((self.out/"weekly_2026-12-06.sent").exists())
    def test_csv_attachment_enabled(self):
        cfg=json.loads(self.cfg_path.read_text())
        cfg.update(attach_csv=True,smtp={"host":"smtp.example.test","from":"uptime@example.test",
                                        "to":["it@example.test"],"tls":"starttls"})
        self.cfg_path.write_text(json.dumps(cfg))
        args=Namespace(config=str(self.cfg_path),week_start="2026-12-06",no_email=False,resend=False)
        with patch.object(w.smtplib,"SMTP") as factory:
            factory.return_value.send_message.return_value={}
            w.run(args)
            message=factory.return_value.send_message.call_args.args[0]
        attachments=list(message.iter_attachments())
        self.assertEqual(len(attachments),1)
        self.assertEqual(attachments[0].get_filename(),"weekly_2026-12-06.csv")
        self.assertEqual(attachments[0].get_payload(decode=True),(self.out/"weekly_2026-12-06.csv").read_bytes())
        for kind in ("html", "plain"):
            self.assertIn("See attached CSV",message.get_body(preferencelist=(kind,)).get_content())

    def test_smtp_test_email_without_database_or_reports(self):
        cfg=json.loads(self.cfg_path.read_text())
        cfg.update(attach_csv=True,smtp={"host":"smtp.example.test","from":"uptime@example.test",
                   "to":["it@example.test"],"tls":"starttls","username":"reporter",
                   "password_file":str(self.root/"smtp-password")})
        (self.root/"smtp-password").write_text("test-password\n")
        self.cfg_path.write_text(json.dumps(cfg))
        self.db.unlink()
        args=Namespace(config=str(self.cfg_path),test_email=True,week_start=None,
                       current_week=False,no_email=False,resend=False)
        with patch.object(w.smtplib,"SMTP") as factory, patch.object(w,"read_source") as source:
            server=factory.return_value
            server.send_message.return_value={}
            w.run(args)
            msg=server.send_message.call_args.args[0]
            self.assertEqual(msg["Subject"],"Weekly Uptime Report | SMTP test")
            self.assertEqual(msg["To"],"it@example.test")
            self.assertEqual(msg["From"],"uptime@example.test")
            self.assertIn("SMTP test email",msg.get_content())
            self.assertEqual(list(msg.iter_attachments()),[])
            server.starttls.assert_called_once()
            server.login.assert_called_once_with("reporter","test-password")
            source.assert_not_called()
            w.run(args)
            self.assertEqual(server.send_message.call_count,2)
        self.assertFalse(self.out.exists())

    def test_smtp_test_refusal_and_conflicting_options(self):
        cfg=dict(self.cfg,smtp={"host":"smtp.example.test","from":"uptime@example.test",
                               "to":["it@example.test"],"tls":"ssl"})
        with patch.object(w.smtplib,"SMTP_SSL") as factory:
            factory.return_value.send_message.return_value={"it@example.test":(550,b"Rejected")}
            with self.assertRaisesRegex(RuntimeError,"SMTP refused 1"):
                w.send_test_email(cfg)
        for option,value in (("no_email",True),("resend",True),("current_week",True),
                             ("week_start","2026-12-06")):
            args=Namespace(config=str(self.cfg_path),test_email=True,week_start=None,
                           current_week=False,no_email=False,resend=False)
            setattr(args,option,value)
            with self.subTest(option=option), patch.object(w,"send_test_email") as smtp:
                with self.assertRaisesRegex(ValueError,"cannot be combined"):
                    w.run(args)
                smtp.assert_not_called()

    def test_attach_csv_flag_validation(self):
        base=json.loads(self.cfg_path.read_text())
        self.assertIs(self.cfg["attach_csv"],False)
        for value in (False,True):
            self.cfg_path.write_text(json.dumps(dict(base,attach_csv=value)))
            self.assertIs(w.load_config(self.cfg_path)["attach_csv"],value)
        for value in (None,"false","true",0,1,[],{}):
            with self.subTest(value=value):
                self.cfg_path.write_text(json.dumps(dict(base,attach_csv=value)))
                with self.assertRaisesRegex(ValueError,"attach_csv"):
                    w.load_config(self.cfg_path)

    def test_comparison_membership(self):
        rows,prev=self.rows()
        index={r["key"]:r for r in prev}
        index["tag:2"]["members"]=(2,)
        w.compare(rows,index,"Saved prior report")
        row=next(r for r in rows if r["key"]=="tag:2")
        self.assertEqual(row["comparison_basis"],"Membership/method changed")
        self.assertIsNone(row["change_pp"])

if __name__=="__main__":
    unittest.main(verbosity=2)
