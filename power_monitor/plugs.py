"""Read smart plugs through deCONZ. Only reads; nothing here ever switches a plug."""
import json
import urllib.request

from . import store

MINUTE = 60_000
HOUR = 60 * MINUTE
# Below this a plug counts as drawing nothing.
IDLE_WATTS = 5


def enabled(config):
    return bool(config["deconz"]["api_key"])


def request(config, path):
    url = f"{config['deconz']['url']}/api/{config['deconz']['api_key']}{path}"
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def _device(item):
    # "aa:bb:...:06-01-0b04" and "aa:bb:...:06-01" belong to the same plug.
    return item["uniqueid"].split("-")[0]


def rows(lights, sensors, now):
    """One row per plug. Values of an unreachable plug are unknown, not zero."""
    measured = {}
    for sensor in sensors.values():
        if sensor["type"] in ("ZHAPower", "ZHAConsumption"):
            state = sensor["state"]
            if state.get("lastupdated") in (None, "none"):
                continue
            measured.setdefault(_device(sensor), {}).update(state)
    result = []
    for light in lights.values():
        if light.get("type") != "Smart plug":
            continue
        reachable = bool(light["state"]["reachable"])
        values = measured.get(_device(light), {}) if reachable else {}
        result.append({
            "ts": now, "device": _device(light), "name": light["name"],
            "reachable": reachable, "switched_on": light["state"]["on"] if reachable else None,
            "power": values.get("power"), "current_ma": values.get("current"),
            "voltage": values.get("voltage"), "energy_wh": values.get("consumption"),
        })
    return result


def sync(db, config, now, request=request):
    found = rows(request(config, "/lights"), request(config, "/sensors"), now)
    with db:
        store.upsert(db, "plug", found)
    return len(found)


def check(db, config, now):
    """Alerts for the plugs listed in config["watch_plugs"]."""
    active = {}
    if not enabled(config):
        return active
    for name, rule in config["watch_plugs"].items():
        # History follows the physical plug, so renaming a plug moves its past with it.
        history = db.execute(
            "SELECT ts, reachable, switched_on, power FROM plug WHERE ts > ? AND device = "
            "(SELECT device FROM plug WHERE name = ? ORDER BY ts DESC LIMIT 1) ORDER BY ts",
            (now - (rule["max_idle_hours"] + 1) * HOUR, name)).fetchall()
        if not history:
            active[f"plug-silent-{name}"] = f"No data from the {name} plug"
            continue
        last = history[-1]
        recent = [r for r in history if r["ts"] >= now - 10 * MINUTE]
        if not recent or not any(r["reachable"] for r in recent):
            active[f"plug-silent-{name}"] = f"The {name} plug has not responded for 10 minutes"
        elif last["switched_on"] == 0:
            active[f"plug-off-{name}"] = f"The {name} socket is switched OFF"
        else:
            period = [r for r in history if r["ts"] >= now - rule["max_idle_hours"] * HOUR]
            covered = period[-1]["ts"] - period[0]["ts"] >= 0.9 * rule["max_idle_hours"] * HOUR
            if covered and all(r["power"] is not None and r["power"] < IDLE_WATTS for r in period):
                active[f"plug-idle-{name}"] = (
                    f"The {name} has drawn no power for {rule['max_idle_hours']} hours")
    return active


def latest(db, since):
    """The newest reading and the energy used per plug since a time."""
    return db.execute(
        "SELECT p.device, p.name, p.power, p.voltage, p.switched_on, p.reachable, p.ts, "
        "(SELECT MAX(energy_wh) - MIN(energy_wh) FROM plug WHERE device = p.device AND ts >= ?) AS used_wh "
        "FROM plug p WHERE p.ts = (SELECT MAX(ts) FROM plug WHERE device = p.device) ORDER BY p.name",
        (since,)).fetchall()


def history(db, since, step=5 * MINUTE):
    """Each plug's latest state, energy used and highest power in each step."""
    result = []
    for row in latest(db, since):
        series = db.execute(
            "SELECT ts / ? * ? AS t, MAX(power) AS w FROM plug "
            "WHERE device = ? AND ts >= ? GROUP BY t ORDER BY t",
            (step, step, row["device"], since))
        result.append({**dict(row), "series": [dict(p) for p in series]})
    return result
