from statistics import median

from . import detect, heater, notify, plugs
from .timeutil import local


def _newest(db, table):
    return db.execute(f"SELECT MAX(ts) FROM {table}").fetchone()[0]


def _sustained(readings, phase, amps, seconds, now):
    """True when every reading in the period is at or above amps and data covers it."""
    recent = [r for r in readings if r["ts"] >= now - seconds * 1000]
    if len(recent) < 3 or recent[-1]["ts"] - recent[0]["ts"] < 0.7 * seconds * 1000:
        return False
    return all(r[phase] is not None and r[phase] >= amps for r in recent)


def _direction(reading):
    production = reading["power_production"]
    if production is None:
        return "import or export unknown"
    return "house is exporting solar" if production > 0 else "house is importing"


def check(db, config, now):
    """Return the alerts that apply right now as {key: message}."""
    limits = config["alerts"]
    active = {}

    newest = _newest(db, "power")
    if newest is None or now - newest > limits["no_data_seconds"] * 1000:
        last = local(newest) if newest else "never"
        active["no-power-data"] = f"No power readings. Last one: {last}"

    newest = _newest(db, "heatpump")
    if newest is not None and now - newest > limits["heatpump_stale_seconds"] * 1000:
        active["no-heatpump-data"] = f"No heat pump data. Last record: {local(newest)}"

    row = db.execute("SELECT alert FROM solar_energy ORDER BY ts DESC LIMIT 1").fetchone()
    if row and row["alert"]:
        active["solar-feed"] = f"Solar data not reliable: {row['alert']}"

    window = max(limits["high_seconds"], limits["fuse_seconds"])
    readings = db.execute(
        "SELECT ts, l1, l2, l3, power_production FROM power WHERE ts BETWEEN ? AND ? ORDER BY ts",
        (now - window * 1000, now),
    ).fetchall()
    for number, phase in enumerate(("l1", "l2", "l3"), 1):
        for name, amps, seconds in (
            ("fuse", limits["fuse_amps"], limits["fuse_seconds"]),
            ("high", limits["high_amps"], limits["high_seconds"]),
        ):
            if _sustained(readings, phase, amps, seconds, now):
                active[f"{name}-current-L{number}"] = (
                    f"L{number} at or above {amps:g} A for {seconds} s, "
                    f"now {readings[-1][phase]:g} A ({_direction(readings[-1])})"
                )

    readings = db.execute(
        "SELECT ts, power_reactive FROM power WHERE ts BETWEEN ? AND ? ORDER BY ts",
        (now - 3_600_000, now),
    ).fetchall()
    runs = detect.motor_runs(readings, config)
    if len(runs) >= limits["motor_starts_per_hour"]:
        typical = median(seconds for _, seconds in runs)
        if typical <= limits["motor_short_run_seconds"]:
            active["motor-short-cycling"] = (
                f"A motor or compressor started {len(runs)} times in the last hour, "
                f"typically running {typical:.0f} s"
            )
    active.update(plugs.check(db, config, now))
    active.update(heater.check(db, config, now))
    return active


def update(db, config, now):
    """Record changes. Returns (new messages, keys that have cleared)."""
    active = check(db, config, now)
    already = {r["key"]: r for r in db.execute("SELECT * FROM alert WHERE closed_ts IS NULL")}
    opened = {k: m for k, m in active.items() if k not in already}
    cleared = sorted(set(already) - set(active))
    with db:
        db.executemany(
            "INSERT INTO alert (key, opened_ts, message) VALUES (?, ?, ?)",
            [(k, now, m) for k, m in opened.items()],
        )
        db.executemany(
            "UPDATE alert SET closed_ts = ? WHERE key = ? AND closed_ts IS NULL",
            [(now, k) for k in cleared],
        )
        if notify.enabled(config):
            for key, message in opened.items():
                notify.queue_alert(db, key, message, now)
            for key in cleared:
                notify.queue_cleared(
                    db, key, already[key]["message"], already[key]["opened_ts"], now)
    return list(opened.values()), cleared
