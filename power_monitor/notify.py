"""Send alerts to an ntfy server.

Messages wait in the database until they are delivered, so none are lost when
the server is down or this program restarts.
"""
import json
import urllib.request

from .timeutil import local

# Alert key prefix: (title, ntfy priority from 1 to 5)
STYLES = {
    "fuse-current": ("Fuse limit reached", 5),
    "high-current": ("High current", 4),
    "motor-short-cycling": ("Motor starting too often", 4),
    "no-power-data": ("Power data stopped", 4),
    "no-heatpump-data": ("Heat pump data stopped", 3),
    "solar-feed": ("Solar data problem", 2),
    "heater-silent": ("Water heater camera not responding", 3),
    "plug-off": ("Socket switched off", 5),
    "plug-idle": ("Appliance not running", 5),
    "plug-silent": ("Smart plug not responding", 4),
}


def enabled(config):
    return bool(config["ntfy"]["url"] and config["ntfy"]["topic"])


def _style(key):
    for prefix, style in STYLES.items():
        if key.startswith(prefix):
            return style
    return "Power monitor", 3


def queue_alert(db, key, message, now):
    title, priority = _style(key)
    _queue(db, title, f"{message}\n{local(now)}", priority, "warning")


def queue_cleared(db, key, message, opened, now):
    title, _ = _style(key)
    _queue(db, f"Resolved: {title}",
           f"Was: {message}\n{local(opened)} to {local(now)}", 2, "white_check_mark")


def queue_report(db, title, text):
    _queue(db, title, text, 3, "bar_chart")


def _queue(db, title, message, priority, tag):
    db.execute(
        "INSERT INTO notification (title, message, priority, tag) VALUES (?, ?, ?, ?)",
        (title, message, priority, tag),
    )


def send(config, title, message, priority, tag):
    settings = config["ntfy"]
    body = {"topic": settings["topic"], "title": title, "message": message,
            "priority": priority, "tags": [tag]}
    headers = {"Content-Type": "application/json"}
    if settings["token"]:
        headers["Authorization"] = f"Bearer {settings['token']}"
    request = urllib.request.Request(
        settings["url"], data=json.dumps(body).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(request, timeout=10):
        pass


def deliver(db, config, send=send):
    """Send waiting messages, oldest first. Returns an error text, or None."""
    if not enabled(config):
        return None
    for row in db.execute("SELECT * FROM notification ORDER BY id").fetchall():
        try:
            send(config, row["title"], row["message"], row["priority"], row["tag"])
        except (OSError, ValueError) as error:
            return f"{type(error).__name__}: {error}"
        with db:
            db.execute("DELETE FROM notification WHERE id = ?", (row["id"],))
    return None
