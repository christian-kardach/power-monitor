"""The water heater, seen by a camera on its indicator light.

The camera counts the on-time itself, so requests that fail lose no energy.
"""
import json
import urllib.request

from . import store

MINUTE = 60_000


def enabled(config):
    return bool(config["water_heater"]["url"])


def request(config):
    url = config["water_heater"]["url"].rstrip("/") + "/state"
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def sync(db, config, now, request=request):
    """Save the camera's state and the changes it has seen."""
    try:
        state = request(config)
    except (OSError, ValueError):
        with db:
            store.upsert(db, "heater", [{"ts": now, "reachable": 0}])
        raise
    with db:
        store.upsert(db, "heater", [{
            "ts": now, "reachable": 1, "is_on": state["on"], "level": state["level"],
            "on_seconds": state["on_seconds"], "boot": state["boot"],
        }])
        # A change is reported many times; its first estimate of the time is kept.
        db.executemany(
            "INSERT OR IGNORE INTO heater_event (boot, seq, ts, is_on) VALUES (?, ?, ?, ?)",
            [(state["boot"], e["seq"], now - e["ago"] * 1000, e["on"]) for e in state["events"]])
    return 1


def usage(db, start, end):
    """(time, seconds on) for each reading from start up to end."""
    previous = db.execute(
        "SELECT boot, on_seconds FROM heater WHERE ts < ? AND on_seconds IS NOT NULL "
        "ORDER BY ts DESC LIMIT 1", (start,)).fetchone()
    for row in db.execute(
            "SELECT ts, boot, on_seconds FROM heater WHERE ts >= ? AND ts < ? "
            "AND on_seconds IS NOT NULL ORDER BY ts", (start, end)):
        # The count starts again from zero when the camera restarts.
        if previous and previous["boot"] == row["boot"]:
            yield row["ts"], max(0, row["on_seconds"] - previous["on_seconds"])
        previous = row


def stats(db, since, now):
    """The latest state, and the on-time and number of starts since a time."""
    latest = db.execute("SELECT ts, reachable, is_on FROM heater ORDER BY ts DESC LIMIT 1").fetchone()
    if not latest:
        return None
    # A camera restart reports the current state as its first change, which is not a start.
    starts = db.execute(
        "SELECT COUNT(*) FROM heater_event WHERE is_on AND seq > 1 AND ts >= ?", (since,)).fetchone()[0]
    return {**dict(latest), "on_seconds": sum(s for _, s in usage(db, since, now + 1)), "starts": starts}


def check(db, config, now):
    if not enabled(config):
        return {}
    seen = db.execute(
        "SELECT COUNT(*) AS total, COUNT(is_on) AS good, MIN(ts) AS first FROM heater WHERE ts >= ?",
        (now - 10 * MINUTE,)).fetchone()
    # Wait for most of ten minutes of attempts before calling it broken.
    if seen["total"] and not seen["good"] and seen["first"] <= now - 8 * MINUTE:
        return {"heater-silent": "The water heater camera has given no reading for 10 minutes"}
    return {}
