"""The system prompt: the personality inside agent-base-prompt.txt, with the city and its weather."""

import asyncio
import functools
import re

from plugins_func.functions.get_weather import cached_report, weather_report

# In place of the weather while no report is in memory
NO_WEATHER = "not loaded yet: if the user asks, call get_weather, for the local city too"


@functools.lru_cache(maxsize=1)
def _template(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def build_prompt(config, loop):
    """{{current_time}} stays: Dialogue fills it at every request. A connection never waits for the
    weather: without a recent report it is fetched in the background, for the next prompt and get_weather."""
    city = config.get("plugins", {}).get("get_weather", {}).get("default_location") or "Roma"
    weather = cached_report(city)
    if not weather:
        asyncio.run_coroutine_threadsafe(weather_report(city), loop)
    voice = config.get("TTS", {}).get(config.get("selected_module", {}).get("TTS"), {})
    values = {
        "base_prompt": config["prompt"],
        "language": voice.get("language") or "Italiano",
        "local_address": city,
        "weather_info": weather or NO_WEATHER,
    }
    # Once over the template only: braces inside the personality are its own text
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: values.get(m[1], m[0]),
                  _template(config.get("prompt_template") or "agent-base-prompt.txt"))
