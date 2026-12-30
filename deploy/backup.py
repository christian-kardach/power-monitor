#!/usr/bin/env python3
"""Nightly backup of the Pi's databases, code and settings to another machine over SSH.

    backup.py            make a backup, send it and remove old ones
    backup.py --verify   fetch the newest backup and check its databases

Runs on the Pi as an ordinary user. Passwords in root-only files are not included.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

DATABASES = [
    "/var/lib/tibber-logger/tibber.db",
    "/var/lib/power-monitor/power.db",
    # The Zigbee network and paired devices
    "/home/chris/.local/share/dresden-elektronik/deCONZ/zll.db",
]
FILES = [
    "/var/www/khloe",
    "/var/www/tibber-logger",
    "/opt/power_monitor/config.json",
    *[f"/etc/systemd/system/{name}.service" for name in (
        "inverter-logger", "tibber-logger", "power-monitor",
        "thermobeacon-api", "kiosk-collector", "khloe-collector")],
]
NTFY_CONFIG = Path("/opt/power_monitor/config.json")
KEY = Path.home() / ".ssh" / "pm_backup_ed25519"


def remote(args, command, **options):
    return subprocess.run(
        ["ssh", "-i", str(KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
         args.host, command], check=True, timeout=900, **options)


def snapshot(source, target):
    """Copy a database safely while it is being written to."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def wanted(item):
    if "__pycache__" in item.name:
        return None
    if not item.issym() and not os.access("/" + item.name, os.R_OK):
        print("not readable, skipped:", "/" + item.name)
        return None
    return item


def build(archive, work):
    with tarfile.open(archive, "w:gz") as tar:
        for database in DATABASES:
            copy = work / Path(database).name
            snapshot(database, copy)
            tar.add(copy, f"databases/{copy.name}")
        for path in FILES:
            if not Path(path).exists():
                print("missing, skipped:", path)
                continue
            tar.add(path, path.lstrip("/"), filter=wanted)


def backup(args):
    name = f"khloe-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        archive = work / name
        build(archive, work)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        part = f"{args.folder}/{name}.part"
        with archive.open("rb") as data:
            remote(args, f"umask 077 && cat > {part}", stdin=data)
        # Only a complete, identical copy gets the final name and allows old ones to go.
        remote(args, f"echo '{digest}  {part}' | sha256sum --check --quiet && "
                     f"mv {part} {args.folder}/{name} && cd {args.folder} && "
                     f"ls -1 khloe-*.tar.gz | sort -r | tail -n +{args.keep + 1} | xargs -r rm --")
        print(f"{time.strftime('%F %T')} saved {name}, {archive.stat().st_size / 1e6:.1f} MB")


def verify(args):
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        archive = work / "latest.tar.gz"
        with archive.open("wb") as out:
            remote(args, f"cd {args.folder} && cat \"$(ls -1 khloe-*.tar.gz | sort | tail -n 1)\"",
                   stdout=out)
        with tarfile.open(archive) as tar:
            names = tar.getnames()
            print(f"{len(names)} entries in the newest backup")
            for database in DATABASES:
                member = f"databases/{Path(database).name}"
                copy = work / Path(database).name
                copy.write_bytes(tar.extractfile(member).read())
                db = sqlite3.connect(copy)
                state = db.execute("PRAGMA integrity_check").fetchone()[0]
                tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                counts = {t: db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
                db.close()
                print(f"{copy.name}: {state} {counts}")
                if state != "ok":
                    raise RuntimeError(f"{copy.name} is damaged")


def notify(message):
    try:
        settings = json.loads(NTFY_CONFIG.read_text())["ntfy"]
        body = {"topic": settings["topic"], "title": "Backup failed",
                "message": message, "priority": 4, "tags": ["warning"]}
        urllib.request.urlopen(urllib.request.Request(
            settings["url"], json.dumps(body).encode(),
            {"Content-Type": "application/json"}), timeout=10).close()
    except (OSError, KeyError, ValueError) as error:
        print("could not notify:", error)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="chris@apollo")
    parser.add_argument("--folder", default="backups/khloe", help="relative to the remote home")
    parser.add_argument("--keep", type=int, default=30)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    try:
        verify(args) if args.verify else backup(args)
    except Exception as error:
        print(f"{time.strftime('%F %T')} FAILED: {error}")
        notify(f"{type(error).__name__}: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
