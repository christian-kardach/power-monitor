# Power monitor

Copies household power, heat pump, room and solar data from the Pi into a local
SQLite database, finds appliances switching on and off, and raises early alerts.

Needs Python 3.9 or newer and no extra packages.

```
py -3.11 -m power_monitor sync                       # fetch new data once
py -3.11 -m power_monitor run                        # keep fetching and checking alerts
py -3.11 -m power_monitor report --hours 24 --steps  # repeating loads, gaps, alerts
py -3.11 -m power_monitor summary --hours 24         # the same findings as JSON
py -3.11 -m power_monitor test-notify                # send a test notification
py -3.11 -m unittest discover tests
```

Data is stored in `data/power.db`. To change a setting from
`power_monitor/config.py`, put it in a `config.json` in this folder. Set at least
`base_url` when the APIs run on another machine. `config.json` is not in Git.

```json
{"base_url": "http://my-pi:9080", "alerts": {"high_amps": 18}}
```

## Phone notifications

Notifications go to an ntfy server and are off until `config.json` has a URL.
Turn them on in one place only, or every alert arrives twice.

```json
{"ntfy": {"url": "http://ntfy.example:8000", "topic": "power-monitor"}}
```

Add `"token"` if the server needs a login. In the ntfy app, subscribe to the
topic on that server. Unsent messages are kept until the server is back.

## Car charging (Zaptec)

With a Zaptec login in `secrets.json`, finished charging sessions are imported
hourly and matching steps are labelled `car`. The login can also control the
charger, although this program only reads. `secrets.json` sits next to
`config.json`, uses the same format and should only be readable by this program.

```json
{"zaptec": {"username": "you@example.com", "password": "..."}}
```

The car is expected on one phase. Change `car.phase` or `car.min_amps` if needed.

## Marking appliances from a phone

`run` also serves a page on port 9081 with **Started** and **Stopped** buttons.
Press when you hear or see an appliance change. The page shows what the power
data saw, and matching loads get the appliance's name in the report (with `?`
after a single match). Set `appliances` or `web_port` (0 turns the page off) in
`config.json`. The page has no login, so keep it on your home network.

## Smart plugs

With a deCONZ API key in `secrets.json` (`deploy/add-deconz-key.py`), plug
readings are recorded every poll. Plugs named in `watch_plugs` raise alerts when
switched off, silent for 10 minutes or drawing nothing for too long. The program
never switches a plug.

## Cost table

The summary includes energy and cost per big load for today and yesterday, priced
from Tibber's running cost. Smart plugs and the car are measured; the heat pumps
and the 600 W heater are estimates, set under `costs` in the config. Network fees
are not included. The monthly column is 30 times the average of up to 7 recent
full days.

## Written reports

With `report.url` set to an OpenAI-compatible server (for example Ollama), an
hourly text is written for the summary and a daily one is sent to ntfy at
`report.notify_hour`. The program decides what is unusual; the model only words
it. Try one with `python -m power_monitor ai-report`.

```json
{"report": {"url": "http://llm.example:11434/v1", "model": "gemma4:latest"}}
```

## Water heater camera

`hardware/water-heater-cam` holds a printable case and
`hardware/water-heater-cam-software` the ESP32-CAM firmware (PlatformIO). Copy
`include/secrets.example.h` to `include/secrets.h`, fill in your Wi-Fi and
upload. Open `http://heatercam.local`, note the brightness with the light off and
on, and set the two thresholds between them. Then run
`deploy/set-heater-camera.py` on the Pi. The cost table uses `water_heater.watts`
(default 1000) for the element. The camera page has no login.

## Backup

`deploy/backup.py` copies the databases, web code and settings from the Pi to
another machine every night (cron), keeps 30 copies and reports failures to ntfy.
Files the user cannot read, such as `secrets.json`, are not included.
`backup.py --verify` checks the newest copy.

## Good to know

- Missing values are stored as NULL, never 0. A load is never matched across a
  gap of more than 60 seconds.
- Loads that change gradually, such as an inverter heat pump, produce few clear
  steps and are mostly missed. So are loads shorter than about 20 seconds.
- Two loads switching within about 30 seconds of each other may be seen as one.
- `var` in the report is reactive power. A high value suggests a motor or
  compressor; near zero suggests a heater.
- While solar is exporting, the currents have no direction, so on/off detection
  is paused. Alerts and motor starts still work.
- Steps marked `solar` or `unknown` may be caused or hidden by the solar panels.
- FusionSolar data is missing from about May to September 2026 (failed dongle).
  Treat that period as unknown if older history is ever imported.
- The `motor-short-cycling` alert means a motor or compressor started at least 6
  times in an hour, with typical runs of 2 minutes or less.
- Alerts are printed, stored in the `alert` table and sent to ntfy if it is on.
- If the machine running this goes down, no alert is sent.
