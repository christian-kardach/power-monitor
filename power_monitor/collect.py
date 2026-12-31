import json
import time
import urllib.parse
import urllib.request

from . import heater, plugs, store, zaptec
from .timeutil import to_iso, to_ms

PAGE_SIZE = 5000
MINUTE = 60_000
DAY = 1440 * MINUTE


def _power(r):
    return [{
        "ts": to_ms(r["timestamp"]),
        "power": r["power"],
        "power_reactive": r.get("powerReactive"),
        "power_production": r.get("powerProduction"),
        "l1": r.get("currentL1"), "l2": r.get("currentL2"), "l3": r.get("currentL3"),
        "v1": r.get("voltagePhase1"), "v2": r.get("voltagePhase2"), "v3": r.get("voltagePhase3"),
        "consumption_today": r.get("accumulatedConsumption"),
        "production_today": r.get("accumulatedProduction"),
        "cost_today": r.get("accumulatedCost"),
    }]


HEATPUMP_FIELDS = (
    "compressor_running", "compressor_rps", "compressor_minutes_24h",
    "add_heat_power_kw", "immersion_power_kw", "immersion_total_kwh",
    "system_status", "heat_pump_status", "heating_circuit_status",
    "outdoor_temp", "primary_flow_temp", "primary_flow_setpoint",
    "return_flow_temp", "hot_water_temp", "hot_water_capacity", "degree_minutes",
)


def _heatpump(r):
    if not r["success"]:
        return []
    updated = r.get("updated_at")
    return [{
        "ts": to_ms(r["fetched_at"]),
        "updated_ts": to_ms(updated) if updated else None,
        **{f: r.get(f) for f in HEATPUMP_FIELDS},
    }]


def _room(r):
    if not r["success"]:
        return []
    ts = to_ms(r["fetched_at"])
    return [
        {"ts": ts, "address": s["address"], "name": s["name"],
         "temperature": s["temperature"], "humidity": s["humidity"]}
        for s in r["sensors"] or [] if not s["stale"]
    ]


def _solar(r):
    return [{"ts": to_ms(r["timestamp"]), "power_kw": r["power_kw"]}]


def _solar_energy(r):
    if not r["success"] and not r.get("alert"):
        return []
    return [{
        "ts": to_ms(r["fetched_at"]),
        "day_kwh": r["day_kwh"], "month_kwh": r["month_kwh"],
        "year_kwh": r["year_kwh"], "lifetime_kwh": r["lifetime_kwh"],
        "alert": r.get("alert"),
    }]


def _inverter(r):
    if not r["success"]:
        return []
    return [{
        "ts": to_ms(r["timestamp"]),
        "active_power_w": r["active_power_w"],
        "battery_power_w": r["battery_power_w"],
        "status": r["status"],
    }]


# table: (endpoint, time field, how far back to re-read, row converter)
# The kiosk revises solar values after the fact, so a full day is re-read.
SOURCES = {
    "power": ("api_tibber.php", "timestamp", 5 * MINUTE, _power),
    "heatpump": ("api_myuplink.php", "fetched_at", 0, _heatpump),
    "room": ("api_thermobeacon.php", "fetched_at", 0, _room),
    "solar": ("api_solar.php", "timestamp", DAY, _solar),
    "solar_energy": ("api_solar_energy.php", "fetched_at", 0, _solar_energy),
    "inverter": ("api_inverter.php", "timestamp", 0, _inverter),
}


def fetch_page(base_url, endpoint, since_ms):
    query = urllib.parse.urlencode({"since": to_iso(since_ms), "limit": PAGE_SIZE})
    with urllib.request.urlopen(f"{base_url}/{endpoint}?{query}", timeout=30) as response:
        body = json.load(response)
    if not body.get("success"):
        raise RuntimeError(f"{endpoint}: {body.get('error', 'request failed')}")
    return body["data"]


def sync_source(db, config, source, fetch=fetch_page):
    """Copy everything new from one endpoint. Returns the number of records read."""
    endpoint, time_field, overlap, convert = SOURCES[source]
    start = to_ms(config["history_start"])
    saved = db.execute("SELECT last_ts FROM sync WHERE source = ?", (source,)).fetchone()
    newest = saved["last_ts"] if saved else start
    since = max(start, newest - overlap)
    count = 0
    while True:
        records = fetch(config["base_url"], endpoint, since)
        if not records:
            return count
        last = to_ms(records[-1][time_field])
        newest = max(newest, last)
        with db:
            store.upsert(db, source, [row for r in records for row in convert(r)])
            db.execute(
                "INSERT INTO sync VALUES (?, ?) "
                "ON CONFLICT (source) DO UPDATE SET last_ts = excluded.last_ts",
                (source, newest),
            )
        count += len(records)
        if last <= since:
            return count
        since = last


def sync(db, config, sources=SOURCES):
    """Sync several sources. One failing source does not stop the others."""
    counts, errors = {}, {}
    for source in sources:
        try:
            counts[source] = sync_source(db, config, source)
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            errors[source] = f"{type(error).__name__}: {error}"
    if plugs.enabled(config):
        try:
            counts["plugs"] = plugs.sync(db, config, round(time.time() * 1000))
        except (OSError, ValueError, KeyError) as error:
            errors["plugs"] = f"{type(error).__name__}: {error}"
    if heater.enabled(config):
        try:
            counts["heater"] = heater.sync(db, config, round(time.time() * 1000))
        except (OSError, ValueError, KeyError) as error:
            errors["heater"] = f"{type(error).__name__}: {error}"
    # The car history comes from the internet, so it is only tried on full syncs.
    if sources is SOURCES and zaptec.enabled(config):
        try:
            counts["zaptec"] = zaptec.sync(db, config, round(time.time() * 1000))
        except (OSError, ValueError, KeyError) as error:
            errors["zaptec"] = f"{type(error).__name__}: {error}"
    return counts, errors
