"""Short written reports from a language model on your own network.

The program decides what is worth noticing; the model only words it. Alerts do
not depend on any of this.
"""
import json
import urllib.request
from statistics import mean

from . import costs, detect, notify, plugs
from .timeutil import local

HOUR = 3_600_000
# Time for the hour's last readings to arrive before it is described.
SETTLE = 120_000
COMPARED = ("Thermia heat pump", "CTC heat pump")

PROMPT = (
    "You write a short report about a home's electricity use for its owner. Use only the facts "
    "given. 'Worth noticing' is the complete list of things that need mentioning: if it says "
    "none, start with 'Nothing unusual.', otherwise start with those things. Never call any other number high, "
    "low or a problem, never guess causes and never calculate. Heat pump and heater figures are "
    "estimates. Money is in kr. Reply with at most 4 short sentences of plain English and "
    "nothing else: no JSON, code blocks, markdown, lists or headings."
)


def enabled(config):
    return bool(config["report"]["url"])


def _window(db, config, start, end):
    """Totals for one period, or None without readings."""
    rows = db.execute(
        "SELECT ts, l1, l2, l3, consumption_today, cost_today FROM power "
        "WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    if not rows:
        return None

    def grown(column):
        values = [r[column] for r in rows if r[column] is not None]
        return values[-1] - values[0] if values and values[-1] >= values[0] else None

    covered = sum(b["ts"] - a["ts"] for a, b in zip(rows, rows[1:])
                  if b["ts"] - a["ts"] <= config["gap_seconds"] * 1000)
    return {
        "bought_kwh": grown("consumption_today"), "cost_kr": grown("cost_today"),
        "highest_amps": max((r[p] for r in rows for p in ("l1", "l2", "l3") if r[p] is not None),
                            default=None),
        "covered": covered / (end - start),
        "loads": {n: v["kwh"] for n, v in costs.day(db, config, start, end)["loads"].items()},
    }


def _round(value):
    return None if value is None else round(value, 1)


def _price(window):
    if window["cost_kr"] is None or not window["bought_kwh"] or window["bought_kwh"] < 0.2:
        return None
    return window["cost_kr"] / window["bought_kwh"]


def hour_facts(db, config, end):
    """What happened in the hour before `end`, compared with the day before it."""
    start = end - HOUR
    now = _window(db, config, start, end)
    if now is None:
        return {"observations": ["No power data was recorded in this hour."]}
    earlier = [w for w in (_window(db, config, start - i * HOUR, end - i * HOUR) for i in range(1, 25))
               if w and w["covered"] >= 0.8]
    seen = [a["message"] for a in db.execute("SELECT message FROM alert WHERE closed_ts IS NULL")]
    if now["covered"] < 0.8:
        seen.append("Power data is incomplete for this hour.")

    loads = {}
    for name, kwh in now["loads"].items():
        past = [w["loads"].get(name, 0) for w in earlier]
        usual = mean(past) if len(past) >= 6 else None
        if kwh >= 0.05:
            loads[name] = {"this_hour": _round(kwh)}
            # Plugs and the car have too little history or regularity for a usual value.
            if name in COMPARED:
                loads[name]["usual_hour"] = _round(usual)
        # A partial hour would look like unusually low use.
        if name in COMPARED and usual is not None and now["covered"] >= 0.8:
            if kwh > 1.5 * usual and kwh - usual >= 1:
                seen.append(f"The {name} used much more than usual: {kwh:.1f} kWh against {usual:.1f}.")
            elif kwh < 0.5 * usual and usual - kwh >= 1:
                seen.append(f"The {name} used much less than usual: {kwh:.1f} kWh against {usual:.1f}.")

    prices = [p for p in map(_price, earlier) if p is not None]
    price = _price(now)
    if price is not None and len(prices) >= 6 and price > 1.3 * mean(prices):
        seen.append(f"Electricity was expensive: {price:.2f} kr/kWh against {mean(prices):.2f}.")
    if now["highest_amps"] is not None and now["highest_amps"] >= 0.9 * config["alerts"]["high_amps"]:
        seen.append(f"A phase reached {now['highest_amps']:.0f} A of the "
                    f"{config['alerts']['fuse_amps']:.0f} A fuse.")
    readings = db.execute("SELECT * FROM power WHERE ts >= ? AND ts < ? ORDER BY ts",
                          (start, end)).fetchall()
    starts = len(detect.motor_runs(readings, config))
    if starts >= config["alerts"]["motor_starts_per_hour"]:
        seen.append(f"A motor or compressor started {starts} times.")
    for name in config["watch_plugs"]:
        row = db.execute(
            "SELECT MAX(power) AS top, MIN(ts) AS first FROM plug WHERE name = ? AND ts >= ? AND ts < ?",
            (name, end - 3 * HOUR, end)).fetchone()
        if row["top"] is not None and row["top"] < plugs.IDLE_WATTS and row["first"] < end - 2.5 * HOUR:
            seen.append(f"The {name} has drawn no power for 3 hours.")

    def totals(found):
        return {key: _round(found[key]) for key in ("bought_kwh", "cost_kr")}

    usual = None
    complete = [w for w in earlier if w["bought_kwh"] is not None and w["cost_kr"] is not None]
    if len(complete) >= 6:
        usual = {key: _round(mean(w[key] for w in complete)) for key in ("bought_kwh", "cost_kr")}
    return {
        "period": f"{local(start, '%H:%M')}-{local(end, '%H:%M')}", "observations": seen,
        "this_hour": totals(now), "usual_hour": usual, "loads_kwh": loads,
    }


def day_facts(db, config, now):
    """Today so far, compared with yesterday up to the same time."""
    start, _ = costs.day_range(now, 0)
    yesterday, _ = costs.day_range(now, 1)
    today = costs.day(db, config, start, now)
    if today is None:
        return {"observations": ["No power data was recorded today."]}
    before = costs.day(db, config, yesterday, yesterday + (now - start))

    def totals(found):
        return {"bought_kwh": _round(found["bought"]["kwh"]), "cost_kr": _round(found["bought"]["cost"])}

    seen = []
    for a in db.execute(
            "SELECT opened_ts, closed_ts, message FROM alert WHERE opened_ts >= ? ORDER BY opened_ts",
            (start,)):
        state = f"resolved at {local(a['closed_ts'], '%H:%M')}" if a["closed_ts"] else "still active"
        seen.append(f"Alert at {local(a['opened_ts'], '%H:%M')}, {state}: {a['message']}")
    if before:
        for key, what, unit in (("kwh", "Electricity bought", "kWh"), ("cost", "The cost", "kr")):
            a, b = today["bought"][key], before["bought"][key]
            if a is not None and b and a > 1.3 * b:
                seen.append(f"{what} is higher than by this time yesterday: "
                            f"{a:.0f} {unit} against {b:.0f}.")
    return {
        "period": f"today until {local(now, '%H:%M')}", "observations": seen,
        "bought_today": totals(today),
        "bought_yesterday_by_this_time": totals(before) if before else None,
        "loads_today": {n: {"kwh": _round(v["kwh"]), "cost_kr": _round(v["cost"])}
                        for n, v in today["loads"].items() if v["kwh"] >= 0.05},
    }


def describe(facts):
    """The facts as plain text. Given JSON, small models tend to answer in JSON."""
    lines = ["Worth noticing:"] + [f"- {o}" for o in facts["observations"] or ["none"]]

    def add(data, indent=""):
        for key, value in data.items():
            label = indent + key.replace("_", " ")
            if isinstance(value, dict):
                lines.append(f"{label}:")
                add(value, indent + "  ")
            elif value is not None:
                lines.append(f"{label}: {value}")

    add({k: v for k, v in facts.items() if k != "observations"})
    return "\n".join(lines)


def ask(config, facts):
    """The model's wording of the facts."""
    settings = config["report"]
    body = {"model": settings["model"], "temperature": 0.2, "messages": [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": describe(facts)}]}
    request = urllib.request.Request(
        settings["url"].rstrip("/") + "/chat/completions", json.dumps(body).encode("utf-8"),
        {"Content-Type": "application/json"})
    # The first request can take long while the model loads.
    with urllib.request.urlopen(request, timeout=300) as response:
        text = json.load(response)["choices"][0]["message"]["content"].strip()
    # A reply in code or JSON is not fit to show; it is asked for again later.
    if not text or text.startswith(("`", "{", "[")):
        raise ValueError("the model did not return plain text")
    return text[:1000]


def run(db, config, now, ask=ask):
    """Write whichever reports are due. Returns how many were written."""
    def missing(ts, kind):
        return not db.execute("SELECT 1 FROM report WHERE ts = ? AND kind = ?", (ts, kind)).fetchone()

    written = 0
    end = now - now % HOUR
    if now - end >= SETTLE and missing(end, "hour"):
        text = ask(config, hour_facts(db, config, end))
        with db:
            db.execute("INSERT INTO report (ts, kind, text) VALUES (?, 'hour', ?)", (end, text))
        written += 1
    today, _ = costs.day_range(now, 0)
    if int(local(now, "%H")) >= config["report"]["notify_hour"] and missing(today, "day"):
        text = ask(config, day_facts(db, config, now))
        with db:
            db.execute("INSERT INTO report (ts, kind, text) VALUES (?, 'day', ?)", (today, text))
            if notify.enabled(config):
                notify.queue_report(db, "Today's energy report", text)
        written += 1
    return written
