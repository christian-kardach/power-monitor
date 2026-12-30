#!/usr/bin/env python3
"""Set the language model server in config.json. Run with sudo, giving its URL."""
import json
import sys
from pathlib import Path

if len(sys.argv) != 2 or not sys.argv[1].startswith("http"):
    sys.exit("usage: set-report-server.py http://host:port/v1")
path = Path(__file__).resolve().parent.parent / "config.json"
settings = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
settings.setdefault("report", {})["url"] = sys.argv[1]
path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
print("report server saved")
