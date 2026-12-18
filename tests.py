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
        self.assertAlmostEqual(index["overall"]["uptime_pct"],80)
        w.compare(rows,{r["key"]:r for r in prev},"Reconstructed using current tags")
        self.assertAlmostEqual(index["monitor:2"]["change_pp"],10)
        self.assertAlmostEqual(index["tag:2"]["change_pp"],5)
        self.assertIsNone(index["overall"]["change_pp"])
        self.assertEqual(index["monitor:1"]["hours_with_data"],168)
        self.assertIn("'=missing",w.csv_bytes(rows).decode("utf-8-sig"))
        self.assertIn("Composite uptime by tag",w.render(self.cfg,self.p,rows)[0])
    def test_check_weighted_and_tag_values(self):
        self.cfg.update(composite_method="check_weighted",tag_grouping="name_value")
        rows,_=self.rows()
        index={r["key"]:r for r in rows}
        self.assertAlmostEqual(index['tag:2:""']["uptime_pct"],100*109/110)
        self.assertEqual(index['tag:2:"duplicate"']["monitor_count"],1)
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
