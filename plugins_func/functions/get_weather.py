"""Weather from Open-Meteo, or from MET Norway when Open-Meteo refuses: both free, no key, worldwide.

Open-Meteo counts the requests of each IP address, and Render's is shared with many other sites."""

import asyncio
import time
from datetime import date, datetime, timedelta, timezone
from statistics import mode
from zoneinfo import ZoneInfo

from config.logger import setup_logging
from plugins_func.functions._shared import DAYS, MAX_S, web_client
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()
_places, _reports = {}, {}  # already found: city -> place, day and city -> (when, report)

GET_WEATHER_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": (
            "Meteo attuale e previsioni dei prossimi 7 giorni di una città. "
            "Se il meteo della città dell'utente è già nel contesto, chiamala solo per le altre."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "Nome della città, per esempio Milano. Vuoto = città dell'utente",
                },
            },
            "required": [],
        },
    },
}

# WMO weather codes used by Open-Meteo
WMO_CODES = {
    0: "sereno", 1: "quasi sereno", 2: "parzialmente nuvoloso", 3: "coperto",
    45: "nebbia", 48: "nebbia con brina",
    51: "pioviggine leggera", 53: "pioviggine", 55: "pioviggine intensa",
    56: "pioviggine gelata", 57: "pioviggine gelata intensa",
    61: "pioggia debole", 63: "pioggia", 65: "pioggia forte",
    66: "pioggia gelata", 67: "pioggia gelata forte",
    71: "neve debole", 73: "neve", 75: "neve forte", 77: "nevischio",
    80: "rovesci deboli", 81: "rovesci", 82: "rovesci violenti",
    85: "rovesci di neve", 86: "forti rovesci di neve",
    95: "temporale", 96: "temporale con grandine", 99: "temporale con forte grandine",
}
# MET Norway's names for the sky, as the closest WMO code; the ones with thunder are all 95
MET_SYMBOLS = {
    "clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3, "fog": 45,
    "lightrain": 61, "rain": 63, "heavyrain": 65, "lightsnow": 71, "snow": 73, "heavysnow": 75,
    "lightsleet": 77, "sleet": 77, "heavysleet": 77,
    "lightsleetshowers": 77, "sleetshowers": 77, "heavysleetshowers": 77,
    "lightrainshowers": 80, "rainshowers": 81, "heavyrainshowers": 82,
    "lightsnowshowers": 85, "snowshowers": 85, "heavysnowshowers": 86,
}


async def _get_json(client, url, params):
    response = await client.get(url, params=params)
    data = response.json() if response.is_success else None
    if data is None or "error" in data:
        # The body says why: {"error": true, "reason": "Daily API request limit exceeded..."}
        raise RuntimeError(f"{response.status_code} {response.text[:200]}")
    return data


async def _find_place(client, location):
    """Name, coordinates and time zone of a city, remembered; None when nobody knows it."""
    key = location.strip().lower()
    place = _places.get(key)
    if place:
        return place
    try:
        data = await _get_json(client, "https://geocoding-api.open-meteo.com/v1/search",
                               {"name": location, "count": 1, "language": "it", "format": "json"})
        if data.get("results"):
            found = data["results"][0]
            place = {**found, "zone": ZoneInfo(found["timezone"])}
    except Exception as e:
        logger.bind(tag=TAG).warning(f"Open-Meteo geocoding, {location}: {e!r}")
    if not place:
        found = await _get_json(client, "https://nominatim.openstreetmap.org/search",
                                {"q": location, "format": "jsonv2", "limit": 1, "addressdetails": 1,
                                 "accept-language": "it"})
        if not found:
            return None
        address, longitude = found[0]["address"], float(found[0]["lon"])
        place = {
            "name": found[0]["name"], "admin1": address.get("state"), "country": address.get("country"),
            "latitude": float(found[0]["lat"]), "longitude": longitude,
            # shortcut: abroad the time zone is guessed from the longitude, an hour or two off:
            # look it up if that ever matters while both Open-Meteo services refuse
            "zone": ZoneInfo("Europe/Rome") if address.get("country_code") == "it"
                    else timezone(timedelta(hours=round(longitude / 15))),
        }
    if len(_places) > 100:
        _places.clear()
    _places[key] = place
    return place


def _report(place, now, days):
    """The text for the model. days, from today on: (date, WMO code, min, max, rain)."""
    name = ", ".join(x for x in (place.get("name"), place.get("admin1"), place.get("country")) if x)
    lines = [f"Località: {name}", f"Adesso: {now}", "Prossimi giorni:"]
    for i, (day, code, low, high, rain) in enumerate(days):
        label = "oggi" if i == 0 else "domani" if i == 1 else DAYS[day.weekday()]
        lines.append(
            f"{label} {day}: {WMO_CODES.get(code, 'n/d')}, min {round(low)} max {round(high)} gradi"
            + (f", pioggia {rain}" if rain else "")
        )
    return "\n".join(lines)


async def _open_meteo(client, place):
    data = await _get_json(client, "https://api.open-meteo.com/v1/forecast", {
        "latitude": place["latitude"], "longitude": place["longitude"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": "auto", "forecast_days": 7,
    })
    now, daily = data["current"], data["daily"]
    return _report(
        place,
        f"{WMO_CODES.get(now['weather_code'], 'n/d')}, {round(now['temperature_2m'])} gradi "
        f"(percepiti {round(now['apparent_temperature'])}), umidità {now['relative_humidity_2m']}%, "
        f"vento {round(now['wind_speed_10m'])} km/h",
        [(date.fromisoformat(day), code, low, high, None if rain is None else f"{rain}%")
         for day, code, low, high, rain in zip(
             daily["time"], daily["weather_code"], daily["temperature_2m_min"],
             daily["temperature_2m_max"], daily["precipitation_probability_max"])],
    )


async def _met_norway(client, place):
    """MET Norway gives hours, then blocks of six, in UTC: they are gathered here into local days.
    It starts from the current hour, so today is only what is left of it."""
    data = await _get_json(client, "https://api.met.no/weatherapi/locationforecast/2.0/compact",
                           {"lat": round(place["latitude"], 4), "lon": round(place["longitude"], 4)})
    now, days = None, {}
    for step in data["properties"]["timeseries"]:
        coming = step["data"].get("next_1_hours") or step["data"].get("next_6_hours")
        if not coming:
            continue  # the last step
        air, symbol = step["data"]["instant"]["details"], coming["summary"]["symbol_code"]
        code = 95 if "thunder" in symbol else MET_SYMBOLS.get(symbol.split("_")[0], 3)
        now = now or (f"{WMO_CODES[code]}, {round(air['air_temperature'])} gradi, "
                      f"umidità {round(air['relative_humidity'])}%, vento {round(air['wind_speed'] * 3.6)} km/h")
        day = datetime.fromisoformat(step["time"].replace("Z", "+00:00")).astimezone(place["zone"]).date()
        days.setdefault(day, []).append(
            (code, air["air_temperature"], coming["details"]["precipitation_amount"]))
    today, rows = datetime.now(place["zone"]).date(), []
    for day in [day for day in days if day >= today][:7]:
        codes, temperatures, rain = zip(*days[day])
        # Even an hour of fog or rain is worth saying; without them, the sky of most of the day
        sky = max(codes) if max(codes) >= 45 else mode(codes)
        rows.append((day, sky, min(temperatures), max(temperatures), f"{round(sum(rain), 1):g} mm"))
    return _report(place, now, rows)


async def fetch_weather_report(location: str):
    """Italian weather report for a city name, or None when the city is not found."""
    async with web_client(timeout=2) as client:  # short: a silent service must leave time for the next
        place = await _find_place(client, location)
        if not place:
            return None
        try:
            return await _open_meteo(client, place)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"Open-Meteo, {location}: {e!r}")
            return await _met_norway(client, place)


def _report_key(location):
    # With the date: a report made before midnight calls "domani" what is now today
    return f"{date.today()} {location.strip().lower()}"


def cached_report(location: str):
    made, report = _reports.get(_report_key(location), (0, None))
    return report if time.monotonic() - made < 30 * 60 else None


async def weather_report(location: str):
    """The report of a city, fetched at most every half hour; None when there is none."""
    report = cached_report(location)
    if not report:
        try:
            report = await asyncio.wait_for(fetch_weather_report(location), MAX_S)
        except Exception as e:
            logger.bind(tag=TAG).error(f"No weather for {location}: {e!r}")
        if report:
            if len(_reports) > 50:
                _reports.clear()  # the cities of the days before too
            _reports[_report_key(location)] = time.monotonic(), report
    return report


@register_function("get_weather", GET_WEATHER_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def get_weather(conn: "ConnectionHandler", location: str = None):
    # The console's "Città" (plugins.get_weather.default_location) is where the board is
    location = location or conn.config.get("plugins", {}).get("get_weather", {}).get("default_location") or "Roma"
    report = await weather_report(location) or f"Non trovo il meteo di {location} in questo momento."
    return ActionResponse(Action.REQLLM, report, None)
