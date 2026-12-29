"""Find appliances switching on and off in the per-phase currents."""
from dataclasses import dataclass
from statistics import median

from .timeutil import sun_elevation

WINDOW = 3


@dataclass
class Step:
    ts: int
    watts: float
    reactive: float
    amps: tuple
    segment: int
    solar: str = "unknown"
    label: str = ""

    @property
    def is_on(self):
        return sum(self.amps) > 0


@dataclass
class Run:
    on: Step
    off: Step

    @property
    def label(self):
        return self.on.label or self.off.label

    @property
    def seconds(self):
        return (self.off.ts - self.on.ts) / 1000

    @property
    def amps(self):
        return tuple((a - b) / 2 for a, b in zip(self.on.amps, self.off.amps))

    @property
    def watts(self):
        return (self.on.watts - self.off.watts) / 2

    @property
    def reactive(self):
        return (self.on.reactive - self.off.reactive) / 2


@dataclass
class Pattern:
    runs: list

    @property
    def amps(self):
        return tuple(median(r.amps[p] for r in self.runs) for p in range(3))

    @property
    def watts(self):
        return median(r.watts for r in self.runs)

    @property
    def reactive(self):
        return median(r.reactive for r in self.runs)

    @property
    def label(self):
        labels = [r.label for r in self.runs if r.label]
        pressed = [name for name in labels if name != "car"]
        if pressed:
            # A single matching press may be a coincidence, so it gets a question mark.
            name = max(set(pressed), key=pressed.count)
            return name if pressed.count(name) > 1 else f"{name}?"
        return "car" if len(labels) > len(self.runs) / 2 else ""

    @property
    def phases(self):
        amps = self.amps
        limit = 0.3 * max(amps)
        return "+".join(f"L{p + 1}" for p in range(3) if amps[p] > limit)

    @property
    def start_intervals(self):
        """Seconds between starts, leaving out pairs separated by missing data."""
        return [
            (b.on.ts - a.on.ts) / 1000
            for a, b in zip(self.runs, self.runs[1:])
            if a.on.segment == b.on.segment
        ]


def load_readings(db, since=0):
    return db.execute(
        "SELECT ts, power, power_reactive, l1, l2, l3, power_production FROM power WHERE ts >= ? ORDER BY ts",
        (since,),
    ).fetchall()


def find_gaps(readings, gap_seconds):
    return [
        (a["ts"], b["ts"]) for a, b in zip(readings, readings[1:])
        if b["ts"] - a["ts"] > gap_seconds * 1000
    ]


def split_segments(readings, gap_seconds):
    """Split where data is missing or solar is being exported.

    A gap must not look like a switch. During export the currents show size but
    not direction, so switching a load on can lower them.
    """
    segments, current = [], []
    for r in readings:
        exporting = (r["power_production"] or 0) > 0
        if exporting or None in (r["l1"], r["l2"], r["l3"], r["power"]):
            if current:
                segments.append(current)
            current = []
            continue
        if current and r["ts"] - current[-1]["ts"] > gap_seconds * 1000:
            segments.append(current)
            current = []
        current.append(r)
    if current:
        segments.append(current)
    return segments


def find_steps(readings, config):
    steps = []
    for number, segment in enumerate(split_segments(readings, config["gap_seconds"])):
        phases = [[r[p] for r in segment] for p in ("l1", "l2", "l3")]
        power = [r["power"] for r in segment]
        reactive = [r["power_reactive"] or 0 for r in segment]

        def change(values, i):
            return median(values[i:i + WINDOW]) - median(values[i - WINDOW:i])

        # Medians on both sides ignore a single odd reading.
        candidates = []
        for i in range(WINDOW, len(segment) - WINDOW + 1):
            amps = tuple(change(p, i) for p in phases)
            size = max(map(abs, amps))
            if size >= config["step_amps"]:
                jump = max(abs(p[i] - p[i - 1]) for p in phases)
                candidates.append((size + jump, i, amps))

        chosen = []
        for _, i, amps in sorted(candidates, reverse=True):
            if all(abs(i - j) >= WINDOW for j, _ in chosen):
                chosen.append((i, amps))
        for i, amps in sorted(chosen):
            steps.append(Step(
                segment[i]["ts"], change(power, i), change(reactive, i), amps, number))
    return steps


def _distance(a, b):
    return max(abs(x - y) for x, y in zip(a, b))


def _similar(rise, drop):
    """One phase may differ a lot, because another load can switch at the same time."""
    differences = [abs(a - b) for a, b in zip(rise, drop)]
    return (
        max(differences) <= max(0.6, 0.45 * max(map(abs, drop)))
        and sum(differences) <= max(0.9, 0.25 * sum(map(abs, drop)))
    )


def pair_runs(steps, config):
    """Match each switch-off with the most similar earlier switch-on.

    Returns the runs and the steps that could not be matched.
    """
    runs, unmatched, waiting = [], [], []
    for step in steps:
        expired = [
            s for s in waiting
            if s.segment != step.segment
            or step.ts - s.ts > config["max_run_hours"] * 3_600_000
        ]
        unmatched += expired
        waiting = [s for s in waiting if s not in expired]
        if (step.watts > 0) != step.is_on:
            # Power and current disagree, so something else changed as well.
            unmatched.append(step)
            continue
        if step.is_on:
            waiting.append(step)
            continue
        drop = tuple(-a for a in step.amps)
        matches = [s for s in waiting if _similar(s.amps, drop)]
        if matches:
            best = min(matches, key=lambda s: (round(_distance(s.amps, drop), 1), -s.ts))
            waiting.remove(best)
            runs.append(Run(best, step))
        else:
            unmatched.append(step)
    runs.sort(key=lambda r: r.on.ts)
    return runs, sorted(unmatched + waiting, key=lambda s: s.ts)


def motor_runs(readings, config):
    """Find motor runs from jumps in reactive power, as (start ms, seconds) pairs.

    Unlike find_steps this also catches runs seen in only one or two readings.
    """
    runs, start = [], None
    for a, b in zip(readings, readings[1:]):
        before, after = a["power_reactive"], b["power_reactive"]
        if None in (before, after) or b["ts"] - a["ts"] > config["gap_seconds"] * 1000:
            start = None
        elif after - before >= config["motor_var"]:
            start = b["ts"]
        elif before - after >= config["motor_var"] and start is not None:
            runs.append((start, (b["ts"] - start) / 1000))
            start = None
    return runs


def group_runs(runs, config):
    """Group runs that use similar current on the same phases.

    Motors draw a varying current, so they get more room, but are never
    grouped with loads that have no reactive power.
    """
    patterns = []
    for run in runs:
        motor = run.reactive >= config["motor_var"]
        tolerance = max(0.6, (0.3 if motor else 0.2) * max(run.amps))
        near = [
            p for p in patterns
            if (p.reactive >= config["motor_var"]) == motor
            and _distance(p.amps, run.amps) <= tolerance
        ]
        if near:
            min(near, key=lambda p: _distance(p.amps, run.amps)).runs.append(run)
        else:
            patterns.append(Pattern([run]))
    return sorted(patterns, key=lambda p: -len(p.runs))


def mark_solar(db, steps, config):
    """Mark each step as dark, solar, no-solar or unknown.

    Solar output can hide or imitate appliances, so only steps in the dark
    (or with confirmed zero output) are safe to learn from.
    """
    for step in steps:
        if sun_elevation(step.ts, config["latitude"], config["longitude"]) < -2:
            step.solar = "dark"
            continue
        row = db.execute(
            "SELECT power_kw FROM solar WHERE ts BETWEEN ? AND ? AND power_kw IS NOT NULL "
            "ORDER BY ABS(ts - ?) LIMIT 1",
            (step.ts - 600_000, step.ts + 600_000, step.ts),
        ).fetchone()
        if row:
            step.solar = "solar" if row["power_kw"] > 0 else "no-solar"
