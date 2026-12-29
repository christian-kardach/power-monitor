"""Import car charging history from the Zaptec cloud. Only reads, never controls.

Sessions appear once the car is unplugged. No names or e-mail addresses are stored.
"""
import json
import urllib.parse
import urllib.request

from . import __version__, store
from .timeutil import to_iso, to_ms

API = "https://api.zaptec.com"
HOUR = 3_600_000
DAY = 24 * HOUR
FIRST = "2020-01-01T00:00:00Z"


def enabled(config):
    return bool(config["zaptec"]["username"] and config["zaptec"]["password"])


def request(path, token=None, form=None, **query):
    url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
    headers = {"User-Agent": f"power-monitor/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = urllib.parse.urlencode(form).encode() if form else None
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as response:
        return json.load(response)


def _rows(session):
    """Turn one session into a session row and its energy rows."""
    start, end = to_ms(session["startDateTime"]), to_ms(session["endDateTime"])
    row = {"id": session["id"], "start_ts": start, "end_ts": end, "kwh": session["energy"]}
    energy, previous = [], start
    for point in session.get("energyDetails") or []:
        ts = to_ms(point["timestamp"])
        if point["energy"] > 0:
            # Each point holds the energy since the last one, at most an hour.
            energy.append({"session_id": session["id"], "ts": ts,
                           "from_ts": max(previous, ts - HOUR), "kwh": point["energy"]})
        previous = ts
    return row, energy


def sync(db, config, now, request=request):
    """Fetch finished sessions, at most once per interval. Returns how many were read."""
    saved = db.execute("SELECT last_ts FROM sync WHERE source = 'zaptec'").fetchone()
    if saved and now - saved["last_ts"] < config["zaptec"]["poll_seconds"] * 1000:
        return 0
    newest = db.execute("SELECT MAX(end_ts) FROM car_session").fetchone()[0]
    since = to_iso(newest - 7 * DAY) if newest else FIRST

    token = request("/oauth/token", form={
        "grant_type": "password", "scope": "openid",
        "username": config["zaptec"]["username"],
        "password": config["zaptec"]["password"],
    })["access_token"]
    sessions = []
    for charger in request("/api/chargers", token)["Data"]:
        cursor = None
        while True:
            query = {"from": since, "to": to_iso(now + DAY),
                     "chargerId": charger["Id"], "pageSize": 200}
            if cursor:
                query["cursor"] = cursor
            page = request("/api/sessions/archived", token, **query)
            sessions += page["sessions"]
            cursor = page.get("cursor")
            if not page.get("hasMore"):
                break

    with db:
        for session in sessions:
            db.execute("DELETE FROM car_energy WHERE session_id = ?", (session["id"],))
            if session.get("voided") or session.get("replacedBySessionId"):
                db.execute("DELETE FROM car_session WHERE id = ?", (session["id"],))
                continue
            row, energy = _rows(session)
            store.upsert(db, "car_session", [row])
            store.upsert(db, "car_energy", energy)
        db.execute(
            "INSERT INTO sync VALUES ('zaptec', ?) "
            "ON CONFLICT (source) DO UPDATE SET last_ts = excluded.last_ts", (now,))
    return len(sessions)


def mark_car(db, steps, config):
    """Label the steps that match the car starting or stopping."""
    car = config["car"]
    phase = ("l1", "l2", "l3").index(car["phase"])
    margin = 600_000
    for step in steps:
        if abs(step.amps[phase]) < car["min_amps"]:
            continue
        if any(abs(a) >= car["min_amps"] for i, a in enumerate(step.amps) if i != phase):
            continue
        if db.execute(
            "SELECT 1 FROM car_energy WHERE from_ts - ? <= ? AND ts + ? >= ? LIMIT 1",
            (margin, step.ts, margin, step.ts),
        ).fetchone():
            step.label = "car"
