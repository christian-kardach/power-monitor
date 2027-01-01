import json
import random
import tempfile
import threading
import urllib.error
import urllib.request
import unittest
from pathlib import Path

from power_monitor import alerts, analysis, collect, config, costs, detect, marks, notify, plugs, report, store, web, zaptec
from power_monitor import heater
from power_monitor.timeutil import sun_elevation, to_ms

START = to_ms("2026-12-28T21:00:00+01:00")


def reading(second, l1=1.0, l2=1.0, l3=1.0, production=0, reactive=0):
    return {"ts": START + second * 1000, "power": 230 * (l1 + l2 + l3),
            "l1": l1, "l2": l2, "l3": l3, "power_production": production,
            "power_reactive": reactive}


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")

    def detect(self, readings):
        steps = detect.find_steps(readings, self.config)
        return (steps, *detect.pair_runs(steps, self.config))

    def test_finds_cycling_load_and_overlapping_three_phase_load(self):
        noise = random.Random(1)
        readings = []
        for s in range(0, 7200, 10):
            cycling = 2.2 if s % 900 >= 600 else 0
            heater = 4.4 if 2000 <= s < 3400 else 0
            readings.append(reading(
                s, *(1 + heater + extra + noise.uniform(-0.1, 0.1) for extra in (cycling, 0, 0))))
        _, runs, unmatched = self.detect(readings)
        patterns = detect.group_runs(runs, self.config)
        self.assertEqual([p.phases for p in patterns], ["L1", "L1+L2+L3"])
        self.assertEqual(len(patterns[0].runs), 7)
        self.assertEqual(set(patterns[0].start_intervals), {900.0})
        self.assertEqual(patterns[1].runs[0].seconds, 1400)
        self.assertEqual(len(unmatched), 1)

    def test_motor_shows_reactive_power(self):
        readings = [reading(s, *([5.0] * 3 if 200 <= s < 500 else [1.0] * 3),
                            reactive=1800 if 200 <= s < 500 else 0) for s in range(0, 800, 10)]
        _, runs, _ = self.detect(readings)
        self.assertEqual([r.reactive for r in runs], [1800])

    def test_export_is_not_used_for_steps(self):
        readings = [reading(s, l1=8, production=3000) for s in range(0, 300, 10)]
        readings += [reading(s, l1=2, production=800) for s in range(300, 600, 10)]
        self.assertEqual(self.detect(readings)[0], [])

    def test_step_where_power_and_current_disagree_is_not_paired(self):
        steps = [detect.Step(START, -900, 0, (5, 0, 0), 0),
                 detect.Step(START + 60_000, 900, 0, (-5, 0, 0), 0)]
        runs, unmatched = detect.pair_runs(steps, self.config)
        self.assertEqual((len(runs), len(unmatched)), (0, 2))

    def test_secrets_file_is_merged(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "config.json").write_text('{"step_amps": 2}')
            Path(folder, "secrets.json").write_text('{"zaptec": {"username": "u"}}')
            loaded = config.load(Path(folder, "config.json"))
        self.assertEqual((loaded["step_amps"], loaded["zaptec"]["username"]), (2, "u"))
        self.assertEqual(loaded["zaptec"]["poll_seconds"], 3600)

    def test_gap_is_not_a_step(self):
        readings = [reading(s, l1=5) for s in range(0, 300, 10)]
        readings += [reading(s, l1=1) for s in range(600, 900, 10)]
        self.assertEqual(self.detect(readings)[0], [])
        self.assertEqual(len(detect.find_gaps(readings, 60)), 1)

    def test_run_is_not_paired_across_a_gap(self):
        readings = [reading(s, l1=1 if s < 100 else 5) for s in range(0, 300, 10)]
        readings += [reading(s, l1=5 if s < 700 else 1) for s in range(600, 900, 10)]
        steps, runs, unmatched = self.detect(readings)
        self.assertEqual((len(steps), len(runs), len(unmatched)), (2, 0, 2))

    def test_single_odd_reading_and_nulls_are_ignored(self):
        readings = [reading(s) for s in range(0, 600, 10)]
        readings[30]["l2"] = 15
        readings[45]["l1"] = None
        self.assertEqual(self.detect(readings)[0], [])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.db = store.connect(":memory:")

    def test_repeat_fills_and_revises_but_never_blanks(self):
        for value in (None, 1.5, None, 2.0):
            store.upsert(self.db, "solar", [{"ts": 1, "power_kw": value}])
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT * FROM solar")], [(1, 2.0)])

    def test_paging_resumes_and_skips_failed_inverter_reads(self):
        ok = {"active_power_w": 5, "battery_power_w": None, "status": "on"}
        data = [
            {"timestamp": f"2026-12-28T22:00:{s:02}Z", "success": s != 20, "error": None, **ok}
            for s in (10, 20, 30)
        ]
        calls = []

        def fetch(base, endpoint, since):
            calls.append(since)
            return [r for r in data if to_ms(r["timestamp"]) > since][:2]

        self.assertEqual(collect.sync_source(self.db, self.config, "inverter", fetch), 3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM inverter").fetchone()[0], 2)
        calls.clear()
        self.assertEqual(collect.sync_source(self.db, self.config, "inverter", fetch), 0)
        self.assertEqual(calls, [to_ms("2026-12-28T22:00:30Z")])


class AlertTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.db = store.connect(":memory:")

    def test_high_current_opens_once_and_clears(self):
        store.upsert(self.db, "power", [reading(s, l2=21) for s in range(0, 301, 10)])
        now = START + 300_000
        opened, _ = alerts.update(self.db, self.config, now)
        self.assertEqual(len(opened), 1)
        self.assertIn("L2 at or above 20 A", opened[0])
        self.assertIn("importing", opened[0])
        self.assertEqual(alerts.update(self.db, self.config, now), ([], []))
        store.upsert(self.db, "power", [reading(310)])
        self.assertEqual(
            alerts.update(self.db, self.config, now + 10_000), ([], ["high-current-L2"]))

    def motor(self, period, run_time):
        store.upsert(self.db, "power", [
            reading(s, reactive=1800 if s % period >= period - run_time else 0)
            for s in range(0, 3601, 10)])
        return alerts.check(self.db, self.config, START + 3_600_000)

    def test_frequent_short_motor_runs_raise_an_alert(self):
        active = self.motor(period=200, run_time=10)
        self.assertIn("started 18 times", active["motor-short-cycling"])

    def test_normal_motor_runs_do_not(self):
        self.assertEqual(self.motor(period=1200, run_time=600), {})

    def test_short_peak_is_ignored_and_missing_data_is_reported(self):
        store.upsert(self.db, "power",
                     [reading(s, l1=24 if s > 200 else 5) for s in range(0, 301, 10)])
        self.assertEqual(alerts.check(self.db, self.config, START + 300_000), {})
        self.assertIn("no-power-data", alerts.check(self.db, self.config, START + 600_000))


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.db = store.connect(":memory:")

    def waiting(self):
        return self.db.execute("SELECT COUNT(*) FROM notification").fetchone()[0]

    def test_off_by_default(self):
        alerts.update(self.db, self.config, START)
        self.assertEqual(self.waiting(), 0)

    def test_messages_wait_for_the_server_and_are_sent_once(self):
        self.config["ntfy"]["url"] = "http://ntfy.invalid"
        sent = []

        def down(*args):
            raise ConnectionRefusedError("down")

        def up(config, title, *rest):
            sent.append(title)

        alerts.update(self.db, self.config, START)
        self.assertIn("down", notify.deliver(self.db, self.config, down))
        store.upsert(self.db, "power", [reading(60)])
        alerts.update(self.db, self.config, START + 60_000)
        self.assertEqual(self.waiting(), 2)
        self.assertIsNone(notify.deliver(self.db, self.config, up))
        self.assertIsNone(notify.deliver(self.db, self.config, up))
        self.assertEqual(sent, ["Power data stopped", "Resolved: Power data stopped"])


class ZaptecTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.db = store.connect(":memory:")

    def session(self, **changes):
        points = [("2026-12-28T13:00:00+00:00", 0), ("2026-12-28T21:00:00+00:00", 3.3),
                  ("2026-12-28T21:15:00+00:00", 0.8)]
        return {"id": "a", "startDateTime": points[0][0], "endDateTime": "2026-12-29T07:00:00+00:00",
                "energy": 4.1, "energyDetails": [{"timestamp": t, "energy": e} for t, e in points],
                **changes}

    def sync(self, now, *pages):
        pages = list(pages)

        def request(path, token=None, form=None, **query):
            if path == "/oauth/token":
                return {"access_token": "x"}
            if path == "/api/chargers":
                return {"Data": [{"Id": "c"}]}
            sessions = pages.pop(0)
            return {"sessions": sessions, "cursor": "n", "hasMore": bool(pages)}

        return zaptec.sync(self.db, self.config, now, request)

    def test_imports_all_pages_once_per_interval_and_removes_voided(self):
        self.assertEqual(self.sync(START, [self.session()], [self.session(id="b")]), 2)
        self.assertEqual(self.sync(START + 60_000), 0)
        first = self.db.execute("SELECT * FROM car_energy ORDER BY ts").fetchone()
        self.assertEqual(first["ts"] - first["from_ts"], 3_600_000)
        self.sync(START + 7_200_000, [self.session(voided=True)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM car_session").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM car_energy").fetchone()[0], 2)

    def test_marks_only_large_single_phase_steps_while_charging(self):
        self.sync(START, [self.session()])
        during = to_ms("2026-12-28T20:30:00Z")
        steps = [detect.Step(ts, 0, 0, amps, 0) for ts, amps in (
            (during, (14.5, 0, 0)), (during, (2.2, 0, 0)), (during, (14, 14, 14)),
            (during - 4 * 3_600_000, (14.5, 0, 0)))]
        zaptec.mark_car(self.db, steps, self.config)
        self.assertEqual([s.label for s in steps], ["car", "", "", ""])


class SummaryTest(unittest.TestCase):
    def test_summary_is_plain_data_from_a_read_only_database(self):
        settings = config.load("does-not-exist.json")
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder, "power.db"))
            db = store.connect(path)
            with db:
                store.upsert(db, "power", [
                    reading(s, l1=8 if 100 <= s % 600 < 300 else 1) for s in range(0, 1800, 10)])
            db.close()
            db = store.connect_readonly(path)
            result = json.loads(json.dumps(analysis.summary(db, settings, START)))
            db.close()
        self.assertEqual([(p["phases"], p["runs"]) for p in result["patterns"]], [("L1", 3)])
        self.assertEqual(result["motor"], {"starts": 0, "run_seconds": None})


class MarkTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.db = store.connect(":memory:")
        store.upsert(self.db, "power",
                     [reading(s, l1=8 if s >= 300 else 1) for s in range(0, 600, 10)])

    def press(self, second, action="on"):
        marks.add(self.db, self.config, "Sauna", action, START + second * 1000)
        return marks.recent(self.db, self.config, START + 900_000)[0]["seen"]

    def test_press_shortly_after_a_step_is_matched(self):
        self.assertEqual(self.press(320), "Seen: +1.6 kW (L1 +7.0 A)")
        steps = detect.find_steps(detect.load_readings(self.db), self.config)
        marks.label_steps(self.db, steps)
        self.assertEqual([s.label for s in steps], ["Sauna"])

    def test_wrong_direction_or_time_is_not_matched(self):
        self.assertEqual(self.press(320, "off"), "No clear change seen")
        self.assertEqual(self.press(500), "No clear change seen")

    def test_unknown_appliance_is_refused(self):
        with self.assertRaises(ValueError):
            marks.add(self.db, self.config, "<script>", "on", START)

    def test_web_page_saves_and_removes_presses(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = {**self.config, "database": str(Path(folder, "p.db")), "web_port": 0}
            server = web.make_server(settings, "127.0.0.1")
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def call(path, body=None, kind="application/json"):
                data = json.dumps(body).encode() if body else None
                request = urllib.request.Request(base + path, data, {"Content-Type": kind})
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.read()

            try:
                self.assertIn(b"Started", call("/"))
                saved = json.loads(call("/marks", {"appliance": "Sauna", "action": "on"}))
                self.assertEqual(len(saved["marks"]), 1)
                with self.assertRaises(urllib.error.HTTPError) as refused:
                    call("/marks", {"appliance": "Sauna", "action": "on"}, "text/plain")
                self.assertEqual(refused.exception.code, 415)
                left = json.loads(call("/remove", {"id": saved["marks"][0]["id"]}))
                self.assertEqual(left["marks"], [])
            finally:
                server.shutdown()
                server.server_close()


class PlugTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.config["deconz"]["api_key"] = "x"
        self.config["watch_plugs"] = {"Freezer": {"max_idle_hours": 6}}
        self.db = store.connect(":memory:")

    def poll(self, now, power=80, on=True, reachable=True):
        answers = {
            "/lights": {"1": {"type": "Smart plug", "name": "Freezer", "uniqueid": "aa-01",
                              "state": {"on": on, "reachable": reachable}}},
            "/sensors": {"2": {"type": "ZHAPower", "uniqueid": "aa-01-0b04",
                               "state": {"power": power, "current": 400, "voltage": 230,
                                         "lastupdated": "2026-12-30T08:00:00"}}},
        }
        plugs.sync(self.db, self.config, now, lambda config, path: answers[path])
        return set(plugs.check(self.db, self.config, now))

    def test_running_freezer_is_quiet_and_off_socket_alerts(self):
        self.assertEqual(self.poll(START), set())
        self.assertEqual(self.poll(START + 30_000, on=False), {"plug-off-Freezer"})

    def test_history_follows_the_plug_when_names_are_swapped(self):
        row = {"reachable": 1, "switched_on": 1, "current_ma": 0, "voltage": 230, "energy_wh": 0}
        def save(ts, device, name, power):
            store.upsert(self.db, "plug", [
                {**row, "ts": ts, "device": device, "name": name, "power": power}])
        save(START, "a", "Freezer", 0)
        save(START, "b", "Dishwasher", 90)
        save(START + 30_000, "a", "Dishwasher", 0)
        save(START + 30_000, "b", "Freezer", 100)
        found = {p["name"]: [s["w"] for s in p["series"]]
                 for p in plugs.history(self.db, START - 60_000)}
        self.assertEqual(found, {"Freezer": [100], "Dishwasher": [0]})

    def test_summary_lists_plugs_with_history(self):
        self.poll(START, power=80)
        self.poll(START + 30_000, power=120)
        plug, = analysis.summary(self.db, self.config, START - 60_000)["plugs"]
        self.assertEqual((plug["name"], plug["power"], [p["w"] for p in plug["series"]]),
                         ("Freezer", 120, [120]))

    def test_unreachable_is_unknown_and_alerts_after_ten_minutes(self):
        self.poll(START)
        self.assertEqual(self.poll(START + 60_000, reachable=False), set())
        self.assertEqual(self.poll(START + 700_000, reachable=False), {"plug-silent-Freezer"})
        row = self.db.execute("SELECT power FROM plug ORDER BY ts DESC").fetchone()
        self.assertIsNone(row["power"])

    def test_long_idle_freezer_alerts(self):
        for minute in range(0, 361, 5):
            active = self.poll(START + minute * 60_000, power=0)
            if minute == 120:
                self.assertEqual(active, set())
        self.assertEqual(active, {"plug-idle-Freezer"})


class CostTest(unittest.TestCase):
    def test_loads_are_priced_and_the_rest_adds_up(self):
        settings = config.load("does-not-exist.json")
        db = store.connect(":memory:")
        start, end = costs.day_range(START, 0)
        # One hour: the Thermia runs for half of it, at 2 kr per kWh.
        store.upsert(db, "power", [
            {"ts": start + s * 1000, "power": 4000, "power_reactive": 1800 if s < 1800 else 0,
             "l1": 5, "l2": 5, "l3": 5, "consumption_today": s / 900, "cost_today": s / 450}
            for s in range(0, 3601, 10)])
        found = costs.day(db, settings, start, end)
        thermia = found["loads"]["Thermia heat pump"]
        self.assertAlmostEqual(thermia["kwh"], 1.9, places=2)
        self.assertAlmostEqual(thermia["cost"], 3.8, places=1)
        self.assertEqual(found["bought"], {"kwh": 4.0, "cost": 8.0})
        self.assertAlmostEqual(found["rest"]["kwh"], 2.1, places=2)
        table = costs.summary(db, settings, start + 3_600_000)
        self.assertIsNone(table["total"]["yesterday"])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.config["ntfy"]["url"] = "http://ntfy.invalid"
        self.db = store.connect(":memory:")
        self.end = START - START % 3_600_000
        store.upsert(self.db, "power", [
            {"ts": self.end - 3_600_000 + s * 1000, "power": 1000, "l1": 19, "l2": 2, "l3": 2,
             "consumption_today": 1 + s / 3600, "cost_today": 2 + s / 1800}
            for s in range(0, 3600, 10)])

    def test_facts_point_out_a_nearly_full_phase(self):
        facts = report.hour_facts(self.db, self.config, self.end)
        self.assertEqual(facts["this_hour"], {"bought_kwh": 1.0, "cost_kr": 2.0})
        self.assertEqual(facts["observations"], ["A phase reached 19 A of the 25 A fuse."])
        self.assertIsNone(facts["usual_hour"])
        text = report.describe(facts)
        self.assertIn("- A phase reached", text)
        self.assertIn("  bought kwh: 1.0", text)
        self.assertNotIn("{", text)

    def test_each_report_is_written_once_and_the_daily_one_is_sent(self):
        self.config["report"]["notify_hour"] = 0
        now = self.end + 300_000
        self.assertEqual(report.run(self.db, self.config, now, lambda c, f: "Fine."), 2)
        self.assertEqual(report.run(self.db, self.config, now, lambda c, f: "Fine."), 0)
        sent = self.db.execute("SELECT title, message FROM notification").fetchall()
        self.assertEqual([tuple(r) for r in sent], [("Today's energy report", "Fine.")])
        self.assertEqual(analysis.summary(self.db, self.config, 0)["report"]["text"], "Fine.")


class HeaterTest(unittest.TestCase):
    def setUp(self):
        self.config = config.load("does-not-exist.json")
        self.config["water_heater"]["url"] = "http://camera.invalid"
        self.db = store.connect(":memory:")

    def poll(self, now, on_seconds, boot=1, events=()):
        state = {"on": True, "level": 200, "on_seconds": on_seconds, "boot": boot,
                 "events": [{"seq": s, "ago": a, "on": o} for s, a, o in events]}
        heater.sync(self.db, self.config, now, lambda config: state)

    def test_on_time_survives_missed_requests_and_camera_restarts(self):
        self.poll(START, 100)
        self.poll(START + 600_000, 400, events=[(2, 300, True)])
        self.poll(START + 630_000, 430, events=[(2, 330, True)])
        self.poll(START + 660_000, 5, boot=2, events=[(1, 5, True)])
        self.poll(START + 690_000, 35, boot=2)
        found = heater.stats(self.db, START, START + 700_000)
        self.assertEqual((found["on_seconds"], found["starts"]), (360, 1))
        store.upsert(self.db, "power", [{"ts": START, "power": 0, "consumption_today": 1, "cost_today": 1}])
        water = costs.day(self.db, self.config, START, START + 700_000)["loads"]["Water heater"]
        self.assertAlmostEqual(water["kwh"], 0.1)

    def test_a_silent_camera_alerts_after_ten_minutes(self):
        def broken(config):
            raise OSError("no route")
        for step in range(21):
            with self.assertRaises(OSError):
                heater.sync(self.db, self.config, START + step * 30_000, broken)
            if step == 2:
                self.assertEqual(heater.check(self.db, self.config, START + step * 30_000), {})
        self.assertIn("heater-silent", heater.check(self.db, self.config, START + 600_000))


    def test_month_is_estimated_from_full_days_only(self):
        settings = config.load("does-not-exist.json")
        db = store.connect(":memory:")
        today, _ = costs.day_range(START, 0)
        start, end = costs.day_range(START, 1)
        span = (end - start) // 1000
        # Yesterday is complete: 24 kWh for 48 kr. The day before has one hour only.
        older, _ = costs.day_range(START, 2)
        for first, seconds in ((start, span), (older, 3600)):
            store.upsert(db, "power", [
                {"ts": first + s * 1000, "power": 1000, "power_reactive": 0, "l1": 1, "l2": 1, "l3": 1,
                 "consumption_today": s / 3600, "cost_today": s / 1800}
                for s in range(0, seconds, 30)])
        table = costs.summary(db, settings, today + 3_600_000)
        self.assertEqual(table["month_basis_days"], 1)
        self.assertAlmostEqual(table["total"]["month"]["cost"], 30 * 48, delta=1)
        self.assertAlmostEqual(table["rows"][-1]["month"]["kwh"], 30 * 24, delta=1)


class SunTest(unittest.TestCase):
    def test_sun_elevation(self):
        self.assertAlmostEqual(sun_elevation(to_ms("2026-12-21T10:50:00Z"), 60.0, 18.0), 6.7, delta=1)
        self.assertAlmostEqual(sun_elevation(to_ms("2026-06-21T10:50:00Z"), 60.0, 18.0), 53.5, delta=1)
        self.assertLess(sun_elevation(to_ms("2026-12-28T20:00:00Z"), 60.0, 18.0), -20)


if __name__ == "__main__":
    unittest.main()
