#!/usr/bin/env python3
"""Set the water heater camera in config.json. Run with sudo."""
import json
import sys
from pathlib import Path

url = sys.argv[1] if len(sys.argv) > 1 else "http://heatercam.local"
path = Path(__file__).resolve().parent.parent / "config.json"
settings = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
settings.setdefault("water_heater", {})["url"] = url
path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
print("water heater camera saved:", url)
