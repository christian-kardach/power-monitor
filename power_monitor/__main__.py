import argparse
import json
import threading
import time
from statistics import median

from . import __version__, alerts, analysis, collect, config as configuration, detect, heater, notify
from . import plugs, report, store, web
from .timeutil import local


def now_ms():
    return int(time.time() * 1000)


def log(message):
    print(f"{local(now_ms())}  {message}", flush=True)


def duration(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02}m" if hours else f"{minutes}m{seconds:02}s"


def check_alerts(db, config):
    opened, cleared = alerts.update(db, config, now_ms())
    for message in opened:
        log(f"ALERT  {message}")
    for key in cleared:
        log(f"cleared  {key}")
    return notify.deliver(db, config)


def command_sync(db, config, args):
    counts, errors = collect.sync(db, config)
    for source, count in counts.items():
        print(f"{source:13} {count} records read")
    for source, error in errors.items():
        print(f"{source:13} FAILED  {error}")
    error = check_alerts(db, config)
    if error:
        print(f"ntfy          FAILED  {error}")
    return 1 if errors else 0


def write_reports(config):
    """Runs beside the collector, as the model can take minutes to answer."""
    try:
        db = store.connect(config["database"])
        try:
            report.run(db, config, now_ms())
        finally:
            db.close()
    except Exception as error:
        log(f"report: {type(error).__name__}: {error}")


def command_run(db, config, args):
    log(f"Version {__version__}. Collecting. Press Ctrl+C to stop.")
    if config["web_port"]:
        try:
            web.start(config)
            log(f"Phone page on port {config['web_port']}")
        except OSError as error:
            log(f"Phone page not started: {error}")
    failing = {}
    next_full = 0
    next_report = 0
    writer = None
    while True:
        full = time.monotonic() >= next_full
        if full:
            next_full = time.monotonic() + config["other_poll_seconds"]
        counts, errors = collect.sync(db, config, collect.SOURCES if full else ["power"])
        error = check_alerts(db, config)
        if error:
            errors["ntfy"] = error
        elif notify.enabled(config):
            counts["ntfy"] = 0
        for source, error in errors.items():
            if source not in failing:
                log(f"{source}: {error}")
            failing[source] = error
        for source in counts:
            if failing.pop(source, None):
                log(f"{source}: working again")
        if (report.enabled(config) and time.monotonic() >= next_report
                and not (writer and writer.is_alive())):
            next_report = time.monotonic() + 300
            writer = threading.Thread(target=write_reports, args=(config,), daemon=True)
            writer.start()
        time.sleep(config["power_poll_seconds"])


def command_test_notify(db, config, args):
    if not notify.enabled(config):
        print("ntfy is off. Set ntfy.url in config.json.")
        return 1
    notify.send(config, "Power monitor test", "Notifications are working.", 3, "electric_plug")
    print(f"Sent to {config['ntfy']['url']}, topic {config['ntfy']['topic']}")
    return 0


def command_ai_report(db, config, args):
    if not report.enabled(config):
        print("Reports are off. Set report.url in config.json.")
        return 1
    now = now_ms()
    facts = (report.day_facts(db, config, now) if args.day
             else report.hour_facts(db, config, now - now % report.HOUR))
    print(json.dumps(facts, indent=2))
    print(report.ask(config, facts))
    return 0


def command_summary(db, config, args):
    since = now_ms() - int(args.hours * 3_600_000)
    print(json.dumps(analysis.summary(db, config, since)))
    return 0


def command_report(db, config, args):
    since = now_ms() - int(args.hours * 3_600_000)
    found = analysis.analyse(db, config, since)
    readings = found.readings
    if not readings:
        print("No readings in this period. Run 'sync' first.")
        return 1

    print(f"{len(readings)} readings, {local(readings[0]['ts'])} to {local(readings[-1]['ts'])}")
    for start, end in detect.find_gaps(readings, config["gap_seconds"]):
        print(f"  missing data: {local(start)} to {local(end)} ({duration((end - start) / 1000)})")

    steps, runs, unmatched = found.steps, found.runs, found.unmatched
    if found.exporting:
        print(f"  {found.exporting} readings skipped for on/off detection while exporting solar")
    clear = sum(len(p.runs) for p in found.patterns)

    print(f"\nRepeating loads ({len(steps)} on/off steps, {clear} complete runs, "
          f"{len(unmatched)} steps without a match)")
    if clear < len(runs):
        print(f"  {len(runs) - clear} runs left out because solar was producing")
    print(f"  {'phases':10} {'watts':>6} {'var':>6}  {'amps L1/L2/L3':16} {'runs':>4}  "
          f"{'run time':>9}  {'starts every':>12}  range")
    for pattern in found.patterns:
        l1, l2, l3 = pattern.amps
        intervals = pattern.start_intervals
        every = duration(median(intervals)) if intervals else "-"
        spread = f"{duration(min(intervals))} to {duration(max(intervals))}" if intervals else ""
        print(f"  {pattern.phases:10} {pattern.watts:6.0f} {pattern.reactive:6.0f}  {f'{l1:.1f}/{l2:.1f}/{l3:.1f}':16} "
              f"{len(pattern.runs):4}  {duration(median(r.seconds for r in pattern.runs)):>9}  "
              f"{every:>12}  {spread}  {pattern.label}".rstrip())

    if args.steps:
        print("\nSteps")
        lonely = {id(s) for s in unmatched}
        for s in steps:
            amps = "/".join(f"{a:+.1f}" for a in s.amps)
            note = "  no match" if id(s) in lonely else ""
            if s.label:
                note += f"  {s.label}"
            print(f"  {local(s.ts)}  {'on ' if s.is_on else 'off'} {s.watts:+6.0f} W  "
                  f"{amps:16}  {s.solar}{note}")

    motor = found.motor
    if motor:
        print(f"\nMotor starts (from reactive power, also works with solar): {len(motor)}, "
              f"typical run {duration(median(s for _, s in motor))}")

    if db.execute("SELECT 1 FROM plug LIMIT 1").fetchone():
        print("\nSmart plugs")
        for p in plugs.latest(db, since):
            watts = "no answer" if not p["reachable"] else (
                "-" if p["power"] is None else f"{p['power']:.0f} W")
            used = "-" if p["used_wh"] is None else f"{p['used_wh'] / 1000:.2f} kWh"
            state = "  SWITCHED OFF" if p["switched_on"] == 0 else ""
            print(f"  {p['name']:14} {watts:>10}  used {used}{state}")

    water = heater.stats(db, since, now_ms())
    if water:
        state = "no answer" if water["is_on"] is None else "ON" if water["is_on"] else "off"
        print(f"\nWater heater: {state}, on {duration(water['on_seconds'])}, "
              f"{water['starts']} starts")

    charging = found.charging
    if charging:
        print("\nCar charging (from Zaptec, times to the nearest hour or so)")
        for c in charging:
            print(f"  {local(c['start'])} to {local(c['end'])}  {c['kwh']:.1f} kWh")

    open_alerts = db.execute("SELECT * FROM alert WHERE closed_ts IS NULL").fetchall()
    print(f"\nOpen alerts: {len(open_alerts)}")
    for alert in open_alerts:
        print(f"  since {local(alert['opened_ts'])}  {alert['message']}")
    return 0


def main():
    parser = argparse.ArgumentParser(prog="power_monitor")
    parser.add_argument("--config", help="path to a config file (default: config.json)")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="fetch new data once").set_defaults(run=command_sync)
    commands.add_parser("run", help="keep fetching and checking").set_defaults(run=command_run)
    commands.add_parser("test-notify", help="send a test notification").set_defaults(
        run=command_test_notify)
    report = commands.add_parser("report", help="show repeating loads, gaps and alerts")
    report.add_argument("--hours", type=float, default=24)
    report.add_argument("--steps", action="store_true", help="list every on/off step")
    report.set_defaults(run=command_report)
    summary = commands.add_parser("summary", help="print the findings as JSON (read-only)")
    summary.add_argument("--hours", type=float, default=24)
    summary.set_defaults(run=command_summary)
    ai = commands.add_parser("ai-report", help="try a written report without saving it")
    ai.add_argument("--day", action="store_true", help="today so far instead of the last hour")
    ai.set_defaults(run=command_ai_report)
    args = parser.parse_args()

    config = configuration.load(args.config)
    read_only = args.run in (command_summary, command_ai_report)
    db = (store.connect_readonly if read_only else store.connect)(config["database"])
    try:
        return args.run(db, config, args)
    except KeyboardInterrupt:
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
