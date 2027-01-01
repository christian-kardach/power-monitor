"""Rough energy and cost per big load, for today and yesterday.

Prices come from Tibber's own running cost, so they follow the price at the time.
Everything except the smart plugs and the car is an estimate.
"""
from datetime import datetime, timedelta

from . import detect, heater

BUCKET = 900_000
# The monthly estimate is the average of up to this many recent full days.
MONTH_BASIS_DAYS = 7
MONTH_DAYS = 30


def day_range(now, days_ago):
    """Local midnight to midnight, days_ago days before now."""
    day = datetime.fromtimestamp(now / 1000).date() - timedelta(days=days_ago)
    start, end = (datetime.combine(d, datetime.min.time()) for d in (day, day + timedelta(days=1)))
    return round(start.timestamp() * 1000), round(end.timestamp() * 1000)


def prices(readings):
    """Cost per kWh in each quarter hour, from the growth of cost and consumption."""
    buckets = {}
    for r in readings:
        if r["cost_today"] is not None and r["consumption_today"] is not None:
            buckets.setdefault(r["ts"] // BUCKET, []).append(r)
    result = {}
    for key, rows in buckets.items():
        kwh = rows[-1]["consumption_today"] - rows[0]["consumption_today"]
        cost = rows[-1]["cost_today"] - rows[0]["cost_today"]
        # Too little bought (or a midnight reset) gives a meaningless ratio.
        if kwh >= 0.02 and cost >= 0:
            result[key] = cost / kwh
    return result


def _price(table, ts):
    if not table:
        return None
    key = ts // BUCKET
    return table[key] if key in table else table[min(table, key=lambda k: abs(k - key))]


def _interpolate(points, x):
    if x <= points[0][0]:
        return points[0][1]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if x <= x2:
            return y1 + (y2 - y1) * (x - x1) / (x2 - x1)
    return points[-1][1]


def _thermia(readings, config):
    watts = config["costs"]["thermia_watts"]
    for a, b in zip(readings, readings[1:]):
        seconds = (b["ts"] - a["ts"]) / 1000
        if seconds <= config["gap_seconds"] and (a["power_reactive"] or 0) > 1000:
            yield a["ts"], watts * seconds / 3_600_000


def _ctc(db, config, start, end):
    rows = db.execute(
        "SELECT ts, compressor_running, compressor_rps, add_heat_power_kw, immersion_power_kw "
        "FROM heatpump WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    for a, b in zip(rows, rows[1:]):
        hours = min(b["ts"] - a["ts"], 600_000) / 3_600_000
        watts = 1000 * ((a["add_heat_power_kw"] or 0) + (a["immersion_power_kw"] or 0))
        if a["compressor_running"]:
            watts += _interpolate(config["costs"]["ctc_watts_by_rps"], a["compressor_rps"] or 0)
        yield a["ts"], watts * hours / 1000


def _small_heater(runs, config):
    """The repeating single-phase load of about 600 W."""
    low, high = config["costs"]["heater_watts"]
    phase = ("l1", "l2", "l3").index(config["costs"]["heater_phase"])
    for run in runs:
        others = [abs(a) for i, a in enumerate(run.amps) if i != phase]
        if low < run.watts < high and abs(run.reactive) < 200 and max(others) < 0.5 and run.seconds < 1200:
            yield run.on.ts, run.watts * run.seconds / 3_600_000


def _plug(db, device, start, end):
    rows = db.execute(
        "SELECT ts, power FROM plug WHERE device = ? AND ts >= ? AND ts < ? ORDER BY ts",
        (device, start, end)).fetchall()
    for a, b in zip(rows, rows[1:]):
        if a["power"] is not None and b["ts"] - a["ts"] <= 120_000:
            yield a["ts"], a["power"] * (b["ts"] - a["ts"]) / 3_600_000_000


def _car(db, start, end):
    for row in db.execute("SELECT from_ts, ts, kwh FROM car_energy WHERE ts > ? AND from_ts < ?",
                          (start, end)):
        middle = (row["from_ts"] + row["ts"]) // 2
        if start <= middle < end:
            yield middle, row["kwh"]


def _total(energy, table):
    kwh = cost = 0.0
    for ts, amount in energy:
        price = _price(table, ts)
        kwh += amount
        cost += amount * price if price is not None else 0
    return {"kwh": kwh, "cost": cost if table else None}


def day(db, config, start, end):
    readings = db.execute(
        "SELECT ts, power, power_reactive, l1, l2, l3, power_production, consumption_today, cost_today "
        "FROM power WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    if not readings:
        return None
    table = prices(readings)
    runs, _ = detect.pair_runs(detect.find_steps(readings, config), config)
    loads = {
        "Thermia heat pump": _total(_thermia(readings, config), table),
        "CTC heat pump": _total(_ctc(db, config, start, end), table),
        "Car charging": _total(_car(db, start, end), table),
        "600 W heater (unknown)": _total(_small_heater(runs, config), table),
    }
    # Loads first seen part way through the day, which would understate a month.
    partial = set()
    plugs = db.execute(
        "SELECT device, name, MIN(ts) AS first, MAX(ts) FROM plug WHERE ts >= ? AND ts < ? GROUP BY device ORDER BY name",
        (start, end)).fetchall()
    for plug in plugs:
        loads[plug["name"]] = _total(_plug(db, plug["device"], start, end), table)
        if plug["first"] > start + 3_600_000:
            partial.add(plug["name"])
    watts = config["water_heater"]["watts"]
    first = db.execute("SELECT MIN(ts) FROM heater WHERE ts >= ? AND ts < ?", (start, end)).fetchone()[0]
    if watts and first:
        if first > start + 3_600_000:
            partial.add("Water heater")
        loads["Water heater"] = _total(
            ((ts, seconds * watts / 3_600_000) for ts, seconds in heater.usage(db, start, end)), table)
    bought = max((r["consumption_today"] for r in readings if r["consumption_today"] is not None), default=None)
    paid = max((r["cost_today"] for r in readings if r["cost_today"] is not None), default=None)
    rest = None
    if bought is not None and paid is not None:
        kwh = bought - sum(v["kwh"] for v in loads.values())
        cost = paid - sum(v["cost"] or 0 for v in loads.values())
        # Solar can supply loads, so they may add up to more than was bought.
        if kwh >= 0 and cost >= 0:
            rest = {"kwh": kwh, "cost": cost}
    covered = sum(b["ts"] - a["ts"] for a, b in zip(readings, readings[1:])
                  if b["ts"] - a["ts"] <= config["gap_seconds"] * 1000)
    return {"loads": loads, "rest": rest, "bought": {"kwh": bought, "cost": paid},
            "covered": covered / (end - start), "partial": partial}


def _month(values):
    values = [v for v in values if v and v["kwh"] is not None and v["cost"] is not None]
    if not values:
        return None
    return {key: MONTH_DAYS * sum(v[key] for v in values) / len(values) for key in ("kwh", "cost")}


def summary(db, config, now):
    """Rows for a table with today, yesterday and an estimated month."""
    past = [day(db, config, *day_range(now, ago)) for ago in range(1, MONTH_BASIS_DAYS + 1)]
    days = {"today": day(db, config, *day_range(now, 0)), "yesterday": past[0]}
    full = [d for d in past if d and d["covered"] >= 0.9]
    names = []
    for found in days.values():
        names += [n for n in (found or {}).get("loads", {}) if n not in names]

    def row(name, pick):
        return {"name": name, **{key: pick(found) if found else None for key, found in days.items()}}

    rows = [row(n, lambda f: f["loads"].get(n)) for n in names]
    for r in rows:
        r["month"] = _month(d["loads"].get(r["name"]) for d in full if r["name"] not in d["partial"])
    total = row("Bought from grid", lambda f: f["bought"])
    total["month"] = _month(d["bought"] for d in full)
    # What the estimated loads leave of the total, so the column adds up.
    rest = row("Everything else", lambda f: f["rest"])
    rest["month"] = None
    if total["month"]:
        left = {key: total["month"][key] - sum(r["month"][key] for r in rows if r["month"])
                for key in ("kwh", "cost")}
        if left["kwh"] >= 0 and left["cost"] >= 0:
            rest["month"] = left
    return {"rows": rows + [rest], "total": total, "month_basis_days": len(full)}
