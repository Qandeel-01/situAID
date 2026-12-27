"""
Hourly forecast weather for fire simulation from Open-Meteo (free, no key): 10 m wind
speed (km/h) and direction (degrees the wind blows FROM), temperature, humidity.
"""
from datetime import datetime, timezone

import httpx

URL = ("https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
       "&hourly=wind_speed_10m,wind_direction_10m,temperature_2m,relative_humidity_2m"
       "&forecast_days=3&timezone=UTC&wind_speed_unit=kmh")


def hourly(lat: float, lon: float, hours: int, client: httpx.Client | None = None) -> list[dict] | None:
    """`hours` hourly steps from the current hour, or None if the forecast is unavailable."""
    own = client is None
    client = client or httpx.Client(timeout=15, headers={"User-Agent": "situAID/2.0 (simulation)"})
    try:
        r = client.get(URL.format(lat=lat, lon=lon))
        r.raise_for_status()
        h = r.json()["hourly"]
    except Exception:
        return None
    finally:
        if own:
            client.close()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    out = []
    for i, t in enumerate(h["time"]):
        ts = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
        if ts < now:
            continue
        out.append({"time": ts.isoformat(), "wind_kmh": h["wind_speed_10m"][i],
                    "wind_from_deg": h["wind_direction_10m"][i], "temp_c": h["temperature_2m"][i],
                    "rh": h["relative_humidity_2m"][i]})
        if len(out) >= hours:
            break
    return out or None


def constant(hours: int, wind_kmh: float, wind_from_deg: float, temp_c: float = 30, rh: float = 20) -> list[dict]:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    from datetime import timedelta
    return [{"time": (now + timedelta(hours=i)).isoformat(), "wind_kmh": wind_kmh,
             "wind_from_deg": wind_from_deg, "temp_c": temp_c, "rh": rh} for i in range(hours)]
