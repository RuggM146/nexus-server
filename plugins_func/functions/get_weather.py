"""Weather from Open-Meteo: free, no key, worldwide (non-commercial use)."""

import httpx
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

GET_WEATHER_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": (
            "Meteo attuale e previsioni dei prossimi 7 giorni di una città. "
            "Il meteo della città dell'utente è già nel contesto: chiamala solo per altre città."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "Nome della città, per esempio Milano. Vuoto = città dell'utente",
                },
                "lang": {"type": "string", "description": "Ignorato: il meteo è in italiano"},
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
DAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]


async def fetch_weather_report(location: str):
    """Italian weather report for a city name, or None when the city or the service is not found."""
    async with httpx.AsyncClient(timeout=10) as client:
        geo = (await client.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": location, "count": 1, "language": "it", "format": "json"},
        )).json()
        if not geo.get("results"):
            return None
        place = geo["results"][0]
        data = (await client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": place["latitude"], "longitude": place["longitude"],
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "auto", "forecast_days": 7,
            },
        )).json()
    from datetime import date

    now, daily = data["current"], data["daily"]
    name = ", ".join(x for x in (place.get("name"), place.get("admin1"), place.get("country")) if x)
    lines = [
        f"Località: {name}",
        f"Adesso: {WMO_CODES.get(now['weather_code'], 'n/d')}, {round(now['temperature_2m'])} gradi "
        f"(percepiti {round(now['apparent_temperature'])}), umidità {now['relative_humidity_2m']}%, "
        f"vento {round(now['wind_speed_10m'])} km/h",
        "Prossimi giorni:",
    ]
    for i, day in enumerate(daily["time"]):
        label = "oggi" if i == 0 else "domani" if i == 1 else DAYS[date.fromisoformat(day).weekday()]
        rain = daily["precipitation_probability_max"][i]
        lines.append(
            f"{label} {day}: {WMO_CODES.get(daily['weather_code'][i], 'n/d')}, "
            f"min {round(daily['temperature_2m_min'][i])} max {round(daily['temperature_2m_max'][i])} gradi"
            + (f", pioggia {rain}%" if rain is not None else "")
        )
    return "\n".join(lines)


@register_function("get_weather", GET_WEATHER_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def get_weather(conn: "ConnectionHandler", location: str = None, lang: str = "it"):
    from core.utils.cache.manager import cache_manager, CacheType

    # The console's "Città" (plugins.get_weather.default_location) is where the board is
    location = location or conn.config.get("plugins", {}).get("get_weather", {}).get("default_location") or "Roma"
    cache_key = f"open_meteo_{location.lower()}"
    report = cache_manager.get(CacheType.WEATHER, cache_key)
    if not report:
        try:
            report = await fetch_weather_report(location)
        except Exception as e:
            logger.bind(tag=TAG).error(f"Open-Meteo error for {location}: {e}")
            report = None
        if not report:
            return ActionResponse(Action.REQLLM, f"Non trovo il meteo di {location} in questo momento.", None)
        cache_manager.set(CacheType.WEATHER, cache_key, report)
    return ActionResponse(Action.REQLLM, report, None)
