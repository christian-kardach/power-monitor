import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "base_url": "http://localhost:9080",
    "database": "data/power.db",
    "history_start": "2026-12-28T00:00:00Z",
    "latitude": 59.3,
    "longitude": 18.1,
    "power_poll_seconds": 30,
    "other_poll_seconds": 300,
    "gap_seconds": 60,
    "step_amps": 1.0,
    "max_run_hours": 24,
    "web_port": 9081,
    # The camera on the water heater light; off without a URL. With the element's
    # watts set, the heater also appears in the cost table.
    "water_heater": {"url": "", "watts": 0},
    # Written reports from an OpenAI-compatible model server; off without a URL
    "report": {"url": "", "model": "gemma4:latest", "notify_hour": 21},
    # Estimates used for the cost table
    "costs": {
        "thermia_watts": 3800,
        "ctc_watts_by_rps": [[30, 600], [45, 700], [55, 850], [75, 3000]],
        "heater_watts": [450, 750], "heater_phase": "l1",
    },
    "deconz": {"url": "http://127.0.0.1", "api_key": ""},
    "watch_plugs": {"Freezer": {"max_idle_hours": 6}, "Fridge": {"max_idle_hours": 6}},
    "appliances": [
        "Thermia compressor", "CTC heat pump", "Water heater", "Sauna", "Car charger", "Other",
    ],
    "motor_var": 500,
    "alerts": {
        "no_data_seconds": 180,
        "heatpump_stale_seconds": 1200,
        "high_amps": 20.0,
        "high_seconds": 300,
        "fuse_amps": 25.0,
        "fuse_seconds": 60,
        "motor_starts_per_hour": 6,
        "motor_short_run_seconds": 120,
    },
    "ntfy": {"url": "", "topic": "power-monitor", "token": ""},
    "zaptec": {"username": "", "password": "", "poll_seconds": 3600},
    "car": {"phase": "l1", "min_amps": 10.0},
}


def load(path=None):
    """Defaults, overridden by config.json and then secrets.json next to it.

    Keep passwords in secrets.json. A program that may not read it still gets
    all other settings.
    """
    sections = ("alerts", "ntfy", "zaptec", "car", "deconz", "costs", "report", "water_heater")
    config = {**DEFAULTS, **{s: dict(DEFAULTS[s]) for s in sections}}
    path = Path(path) if path else ROOT / "config.json"
    for file in (path, path.with_name("secrets.json")):
        try:
            user = json.loads(file.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, PermissionError):
            continue
        for section in sections:
            config[section].update(user.pop(section, {}))
        config.update(user)
    config["database"] = str(ROOT / config["database"])
    return config
