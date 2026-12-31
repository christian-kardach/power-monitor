import sqlite3
from pathlib import Path

# All ts columns are Unix time in milliseconds. NULL means not recorded, never zero.
SCHEMA = """
CREATE TABLE IF NOT EXISTS power (
    ts INTEGER PRIMARY KEY,
    power REAL, power_reactive REAL, power_production REAL,
    l1 REAL, l2 REAL, l3 REAL, v1 REAL, v2 REAL, v3 REAL,
    consumption_today REAL, production_today REAL, cost_today REAL
);
CREATE TABLE IF NOT EXISTS heatpump (
    ts INTEGER PRIMARY KEY,
    updated_ts INTEGER,
    compressor_running INTEGER, compressor_rps REAL, compressor_minutes_24h REAL,
    add_heat_power_kw REAL, immersion_power_kw REAL, immersion_total_kwh REAL,
    system_status TEXT, heat_pump_status TEXT, heating_circuit_status TEXT,
    outdoor_temp REAL, primary_flow_temp REAL, primary_flow_setpoint REAL,
    return_flow_temp REAL, hot_water_temp REAL, hot_water_capacity REAL,
    degree_minutes REAL
);
CREATE TABLE IF NOT EXISTS room (
    ts INTEGER, address TEXT, name TEXT, temperature REAL, humidity REAL,
    PRIMARY KEY (ts, address)
);
CREATE TABLE IF NOT EXISTS solar (
    ts INTEGER PRIMARY KEY,
    power_kw REAL
);
CREATE TABLE IF NOT EXISTS solar_energy (
    ts INTEGER PRIMARY KEY,
    day_kwh REAL, month_kwh REAL, year_kwh REAL, lifetime_kwh REAL, alert TEXT
);
CREATE TABLE IF NOT EXISTS inverter (
    ts INTEGER PRIMARY KEY,
    active_power_w REAL, battery_power_w REAL, status TEXT
);
CREATE TABLE IF NOT EXISTS car_session (
    id TEXT PRIMARY KEY,
    start_ts INTEGER, end_ts INTEGER, kwh REAL
);
CREATE TABLE IF NOT EXISTS car_energy (
    session_id TEXT, ts INTEGER, from_ts INTEGER, kwh REAL,
    PRIMARY KEY (session_id, ts)
);
CREATE TABLE IF NOT EXISTS plug (
    ts INTEGER, device TEXT, name TEXT, reachable INTEGER, switched_on INTEGER,
    power REAL, current_ma REAL, voltage REAL, energy_wh REAL,
    PRIMARY KEY (ts, device)
);
CREATE TABLE IF NOT EXISTS heater (
    ts INTEGER PRIMARY KEY,
    reachable INTEGER, is_on INTEGER, level REAL, on_seconds INTEGER, boot INTEGER
);
CREATE TABLE IF NOT EXISTS heater_event (
    boot INTEGER, seq INTEGER, ts INTEGER, is_on INTEGER,
    PRIMARY KEY (boot, seq)
);
CREATE TABLE IF NOT EXISTS report (
    ts INTEGER, kind TEXT, text TEXT NOT NULL,
    PRIMARY KEY (ts, kind)
);
CREATE TABLE IF NOT EXISTS mark (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL, appliance TEXT NOT NULL, action TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync (
    source TEXT PRIMARY KEY,
    last_ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alert (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL,
    opened_ts INTEGER NOT NULL,
    closed_ts INTEGER,
    message TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS alert_open ON alert (key) WHERE closed_ts IS NULL;
CREATE TABLE IF NOT EXISTS notification (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL, message TEXT NOT NULL,
    priority INTEGER NOT NULL, tag TEXT NOT NULL
);
"""

KEYS = {"room": ("ts", "address"), "car_session": ("id",), "plug": ("ts", "device"), "car_energy": ("session_id", "ts")}


def connect(path):
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def connect_readonly(path):
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def upsert(db, table, rows):
    """Insert rows. A repeated row may revise or fill in values, but never blank them."""
    if not rows:
        return
    columns = list(rows[0])
    keys = KEYS.get(table, ("ts",))
    updates = ", ".join(
        f"{c} = COALESCE(excluded.{c}, {table}.{c})" for c in columns if c not in keys
    )
    db.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(':' + c for c in columns)}) "
        f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET {updates}",
        rows,
    )
