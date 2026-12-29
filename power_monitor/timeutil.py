import math
from datetime import datetime, timezone


def to_ms(text):
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"timestamp has no UTC offset: {text}")
    return round(moment.timestamp() * 1000)


def to_iso(ms):
    moment = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def local(ms, fmt="%Y-%m-%d %H:%M:%S"):
    return datetime.fromtimestamp(ms / 1000).strftime(fmt)


def sun_elevation(ms, latitude, longitude):
    """Approximate solar elevation in degrees, good to about one degree."""
    moment = datetime.fromtimestamp(ms / 1000, timezone.utc)
    day = moment.timetuple().tm_yday
    hour = moment.hour + moment.minute / 60
    declination = math.radians(-23.44 * math.cos(math.radians(360 / 365 * (day + 10))))
    b = math.radians(360 / 365 * (day - 81))
    equation_minutes = 9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
    solar_hour = hour + longitude / 15 + equation_minutes / 60
    hour_angle = math.radians(15 * (solar_hour - 12))
    lat = math.radians(latitude)
    return math.degrees(
        math.asin(
            math.sin(lat) * math.sin(declination)
            + math.cos(lat) * math.cos(declination) * math.cos(hour_angle)
        )
    )
