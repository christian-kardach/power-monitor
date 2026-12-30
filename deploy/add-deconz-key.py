#!/usr/bin/env python3
"""Copy the deCONZ access key into power_monitor's secrets.json. Run with sudo."""
import json
import shutil
from pathlib import Path

key = Path("/home/chris/.config/deconz_key").read_text().strip()
secrets = Path("/opt/power_monitor/secrets.json")
settings = json.loads(secrets.read_text(encoding="utf-8-sig")) if secrets.exists() else {}
settings["deconz"] = {"api_key": key}
secrets.touch(mode=0o600)
secrets.write_text(json.dumps(settings, indent=2), encoding="utf-8")
secrets.chmod(0o600)
shutil.chown(secrets, "power-monitor")
print("deCONZ key saved")
