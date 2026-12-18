#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


def render_timer(config, template):
    timezone = config.get("timezone", "America/New_York")
    if not isinstance(timezone, str) or not re.fullmatch(r"[A-Za-z0-9_+./-]+", timezone):
        raise ValueError("timezone must be an IANA timezone name")
    ZoneInfo(timezone)
    if template.count("@TIMEZONE@") != 1:
        raise ValueError("timer template must contain exactly one @TIMEZONE@ placeholder")
    return template.replace("@TIMEZONE@", timezone)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/kuma-weekly/config.json"))
    parser.add_argument("--template", type=Path,
                        default=Path(__file__).with_name("kuma-weekly.timer"))
    parser.add_argument("--output", type=Path,
                        default=Path("/etc/systemd/system/kuma-weekly.timer"))
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    rendered = render_timer(config, args.template.read_text(encoding="utf-8"))
    args.output.write_text(rendered, encoding="utf-8", newline="\n")
    print(f"Generated {args.output}. Run systemctl daemon-reload and restart the timer to apply.")


if __name__ == "__main__":
    main()
