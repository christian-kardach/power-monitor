"""One analysis shared by the text report and the JSON summary, so they always agree."""
from dataclasses import dataclass
from statistics import median

from . import costs, detect, heater, marks, plugs, zaptec


@dataclass
class Analysis:
    readings: list
    steps: list
    runs: list
    unmatched: list
    patterns: list
    motor: list
    charging: list

    @property
    def exporting(self):
        return sum((r["power_production"] or 0) > 0 for r in self.readings)


def analyse(db, config, since):
    readings = detect.load_readings(db, since)
    steps = detect.find_steps(readings, config)
    detect.mark_solar(db, steps, config)
    zaptec.mark_car(db, steps, config)
    # A database opened read-only may not have the table yet.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'mark'").fetchone():
        marks.label_steps(db, steps)
    runs, unmatched = detect.pair_runs(steps, config)
    # Runs recorded while solar was producing may be caused by the panels.
    clear = [r for r in runs if "solar" not in (r.on.solar, r.off.solar)]
    charging = db.execute(
        "SELECT MIN(from_ts) AS start, MAX(ts) AS end, SUM(kwh) AS kwh FROM car_energy "
        "WHERE ts >= ? GROUP BY session_id ORDER BY start", (since,)).fetchall()
    return Analysis(readings, steps, runs, unmatched, detect.group_runs(clear, config),
                    detect.motor_runs(readings, config), charging)


def summary(db, config, since, now=None):
    """The analysis and recent alerts as plain data, for other programs."""
    found = analyse(db, config, since)
    patterns = [{
        "phases": p.phases,
        "watts": p.watts,
        "reactive": p.reactive,
        "label": p.label,
        "runs": len(p.runs),
        "run_seconds": median(r.seconds for r in p.runs),
        "every_seconds": median(p.start_intervals) if p.start_intervals else None,
        "last_ts": max(r.off.ts for r in p.runs),
    } for p in found.patterns]
    alerts = db.execute(
        "SELECT opened_ts, closed_ts, message FROM alert "
        "ORDER BY closed_ts IS NOT NULL, opened_ts DESC LIMIT 8")
    # A database opened read-only may not have the table yet.
    has_plugs = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'plug'").fetchone()
    latest = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'report'").fetchone():
        latest = db.execute(
            "SELECT ts, text FROM report WHERE kind = 'hour' ORDER BY ts DESC LIMIT 1").fetchone()
    water = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'heater'").fetchone() and found.readings:
        water = heater.stats(db, since, now or max(
            found.readings[-1]["ts"], db.execute("SELECT MAX(ts) FROM heater").fetchone()[0] or 0))
    return {
        "patterns": patterns,
        "water_heater": water,
        "report": dict(latest) if latest else None,
        "plugs": plugs.history(db, since) if has_plugs else [],
        # The newest reading stands in for "now" when none is given.
        "costs": costs.summary(db, config, now or found.readings[-1]["ts"])
        if has_plugs and found.readings else None,
        "alerts": [dict(a) for a in alerts],
        "motor": {
            "starts": len(found.motor),
            "run_seconds": median(s for _, s in found.motor) if found.motor else None,
        },
        "charging": [dict(c) for c in found.charging],
        "exporting_readings": found.exporting,
    }
