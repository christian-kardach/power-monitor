"""Button presses saying "this appliance just started or stopped", matched to the power data."""
from . import detect

# A person presses a little after hearing something, rarely before it happens.
BEFORE = 90_000
AFTER = 30_000
CONTEXT = 300_000


def add(db, config, appliance, action, now):
    if appliance not in config["appliances"] or action not in ("on", "off"):
        raise ValueError("unknown appliance or action")
    with db:
        db.execute("INSERT INTO mark (ts, appliance, action) VALUES (?, ?, ?)",
                   (now, appliance, action))


def remove(db, mark_id):
    with db:
        db.execute("DELETE FROM mark WHERE id = ?", (mark_id,))


def _in_window(ts, mark):
    return mark["ts"] - BEFORE <= ts <= mark["ts"] + AFTER


def closest_step(steps, mark):
    found = [s for s in steps if s.is_on == (mark["action"] == "on") and _in_window(s.ts, mark)]
    return min(found, key=lambda s: abs(s.ts - mark["ts"]), default=None)


def label_steps(db, steps):
    """Name the steps that match a button press."""
    for mark in db.execute("SELECT * FROM mark ORDER BY ts"):
        step = closest_step(steps, mark)
        if step:
            step.label = mark["appliance"]


def _motor_change(readings, config, mark):
    """Reactive power still shows motors while solar is exporting."""
    for a, b in zip(readings, readings[1:]):
        if None in (a["power_reactive"], b["power_reactive"]) or not _in_window(b["ts"], mark):
            continue
        change = b["power_reactive"] - a["power_reactive"]
        if abs(change) >= config["motor_var"] and (change > 0) == (mark["action"] == "on"):
            return change
    return None


def explain(db, config, mark, now):
    """Describe in words what the power data showed around one press."""
    readings = detect.load_readings(db, mark["ts"] - CONTEXT)
    readings = [r for r in readings if r["ts"] <= mark["ts"] + CONTEXT]
    step = closest_step(detect.find_steps(readings, config), mark)
    if step:
        phases = "+".join(f"L{i + 1} {a:+.1f} A" for i, a in enumerate(step.amps) if abs(a) >= 0.5)
        return f"Seen: {step.watts / 1000:+.1f} kW ({phases.replace('+L', ', L')})"
    change = _motor_change(readings, config, mark)
    if change:
        return f"Seen: a motor {'started' if change > 0 else 'stopped'}"
    newest = readings[-1]["ts"] if readings else 0
    # A step needs a few readings on both sides before it can be found.
    if newest < mark["ts"] + AFTER + 30_000 and now < mark["ts"] + CONTEXT:
        return "Waiting for data..."
    if any((r["power_production"] or 0) > 0 and _in_window(r["ts"], mark) for r in readings):
        return "Cannot tell: solar was exporting"
    return "No clear change seen"


def recent(db, config, now, limit=10):
    rows = db.execute("SELECT * FROM mark ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
    return [{**dict(m), "seen": explain(db, config, m, now)} for m in rows]
