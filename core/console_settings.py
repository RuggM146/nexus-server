"""Web Console settings that must survive Render restarts.

Render Free wipes the disk at every spin-down, restart and deploy. The console
writes the few values it edits (personality prompt, LLM model/temperature/max
tokens, TTS voice, the board's fingerprint) to data/console.yaml and, when GITHUB_TOKEN is set, commits
that file to the repository. The commit does not redeploy ("[skip render]"), so a
save never cuts a conversation: every start fetches the file (fetch_settings) and
config_loader merges it over data/.config.yaml.

API keys and the user's own data (memories, alarms) are never written here: the repository
is public.
"""

import asyncio
import base64
import datetime
import os
import re
import time

import aiohttp
import yaml

from config.config_loader import merge_configs

SETTINGS_FILE = "data/console.yaml"
GITHUB_API = "https://api.github.com"


def extract_settings(config: dict) -> dict:
    """The console-editable values of the running config, without any key."""
    selected = config.get("selected_module", {})
    settings = {"prompt": config.get("prompt", "")}
    llm_name = selected.get("LLM")
    llm = config.get("LLM", {}).get(llm_name)
    if llm is not None:
        settings["LLM"] = {
            llm_name: {k: llm[k] for k in ("model_name", "temperature", "max_tokens") if k in llm}
        }
    tts_name = selected.get("TTS")
    tts = config.get("TTS", {}).get(tts_name)
    if tts is not None and "voice" in tts:
        settings["TTS"] = {tts_name: {k: tts[k] for k in ("voice", "pitch", "rate") if k in tts}}
    if "nexus_device" in config:
        settings["nexus_device"] = config["nexus_device"]
        settings["wakeup_words"] = config.get("wakeup_words", [])
    if config.get("tools_chosen"):
        # Only once the catalog was saved: until then new default tools keep reaching the board
        intent = config["selected_module"]["Intent"]
        settings["tools_chosen"] = True
        settings["Intent"] = {intent: {"functions": config["Intent"][intent]["functions"]}}
    city = config.get("plugins", {}).get("get_weather", {}).get("default_location")
    if city:
        settings["plugins"] = {"get_weather": {"default_location": city}}
    # Voices chosen for each character (core/characters.py), the enrolled board (core/board_link.py)
    # and the number that signs the panel's sessions out (core/web_security.py)
    settings.update({k: config[k] for k in ("character_voices", "nexus_board", "panel_session") if config.get(k)})
    return settings


# ---- Tool catalog: what the assistant can do, switched on and off from the console

TOOL_CATALOG = [
    {"id": "get_weather", "name": "Meteo",
     "description": "«Che tempo fa domani?» Oggi e i prossimi 7 giorni, per la città della scheda o qualsiasi altra (Open-Meteo o MET Norway)."},
    {"id": "play_radio", "name": "Radio",
     "description": "«Metti Radio Deejay», «accendi la radio». Le radio italiane e del mondo (Radio Browser). Si ferma con il tasto centrale K2."},
    {"id": "play_podcast", "name": "Podcast",
     "description": "«Metti l'ultima puntata del podcast Indagini». La più recente, o quella di cui dici il titolo (elenco di Apple Podcasts). Si ferma con il tasto centrale K2."},
    {"id": "get_news", "name": "Notizie",
     "description": "«Che notizie ci sono?», «novità dello sport». Le ultime dell'ANSA: principali, mondo, politica, economia, cronaca, sport, tecnologia, cultura."},
    {"id": "get_football", "name": "Calcio",
     "description": "«Quando gioca la Roma?», «classifica di Serie A». Partite, risultati e classifiche: Serie A e B, Coppa Italia, coppe europee e nazionali (ESPN)."},
    {"id": "convert_currency", "name": "Cambio valute",
     "description": "«Quanto sono 50 dollari in euro?» Il cambio ufficiale del giorno (Banca centrale europea)."},
    {"id": "web_search", "name": "Ricerca sul web", "needs": "TAVILY_API_KEY",
     "description": "«Cerca su internet…». Risultati recenti dal web (Tavily, 1000 ricerche gratis al mese)."},
    {"id": "gioca", "name": "Giochi",
     "description": "«Giochiamo a un quiz». Quiz, indovinelli, vero o falso, venti domande, storia a bivi, indovina il numero, catena di parole. Ogni tanto può proporne uno lui."},
    {"id": "cambia_personaggio", "name": "Cambio di personaggio",
     "description": "«Parla come Socrate», «torna normale». Cambia personalità, voce e colore delle luci, anche per le volte dopo."},
    {"id": "nuova_conversazione", "name": "Nuova conversazione",
     "description": "«Nuova conversazione», «ricominciamo». Archivia la chat e riparte da zero."},
]


def _functions(config: dict) -> list:
    intent = config.get("selected_module", {}).get("Intent")
    return config.setdefault("Intent", {}).setdefault(intent, {}).setdefault("functions", [])


def tool_catalog(config: dict) -> list:
    enabled = set(_functions(config))
    return [{**tool, "enabled": tool["id"] in enabled,
             "available": not tool.get("needs") or bool(os.environ.get(tool["needs"]))}
            for tool in TOOL_CATALOG]


def set_enabled_tools(config: dict, tool_ids) -> str | None:
    """Turns on exactly these catalog tools; tools outside the catalog stay as they are."""
    catalog = [tool["id"] for tool in TOOL_CATALOG]
    if not isinstance(tool_ids, list) or not all(t in catalog for t in tool_ids):
        return "Strumento sconosciuto."
    functions = _functions(config)
    functions[:] = [f for f in functions if f not in catalog] + [t for t in catalog if t in tool_ids]
    config["tools_chosen"] = True
    return None


# ---- Board settings, delivered with the board's next version check (core/api/ota_handler.py)

WAKE_WORD_RE = re.compile(r"^[a-z]+( [a-z]+){0,4}$")  # letters without accents: the board spells them

# The board's model only knows English phonemes and reads the wake word as English ("socrate"
# becomes "sock-rate"): it also gets the Italian reading, spelled in its phoneme letters
# (managed_components/espressif__esp-sr/tool/multinet_g2p.py), so both pronunciations wake it.
_IT_LETTERS = {"a": "n", "e": "f", "i": "m", "o": "b", "u": "o", "y": "m", "b": "B", "d": "D",
               "f": "F", "l": "L", "m": "M", "n": "N", "p": "P", "r": "R", "s": "S", "t": "T",
               "v": "V", "k": "K", "c": "K", "g": "G", "q": "K", "w": "W", "j": "Y", "x": "KS",
               "z": "TS", "h": ""}
_SOFT = ("p", "q", "s", "LY")  # c, g, sc, gl before i/e: the i before a vowel is silent ("ciao")


def italian_phonemes(text: str) -> str:
    words = []
    for word in text.split():
        w = re.sub(r"([^aeiou])\1", r"\1", word)  # double consonants are said once here
        out, i = "", 0
        while i < len(w):
            c, n1, n2 = w[i], w[i + 1:i + 2], w[i + 2:i + 3]
            step = 1
            if c in "cg" and n1 == "h":
                out, step = out + ("K" if c == "c" else "G"), 2
            elif c == "s" and n1 == "c" and n2 in ("e", "i"):
                out, step = out + "s", 2
            elif c in "cg" and n1 in ("e", "i"):
                out += "p" if c == "c" else "q"
            elif c == "g" and n1 == "n":
                out, step = out + "NY", 2
            elif c == "g" and n1 == "l" and n2 == "i":
                out, step = out + "LY", 2
            elif c == "q" and n1 == "u":
                out, step = out + "KW", 2
            else:
                out += _IT_LETTERS.get(c, "")
            i += step
            if out.endswith(_SOFT) and w[i:i + 1] == "i" and w[i + 1:i + 2] in tuple("aeiou"):
                i += 1
        words.append(out)
    return " ".join(words)

# The Wi-Fi password is a secret: kept in memory only (never in console.yaml, the repository is
# public) until the board it was meant for collects it, then dropped.
pending_wifi: dict = {}
last_device_id = None  # board that last checked in: the Wi-Fi goes to it only
# What it said then, for the console. update_failed: a firmware that did not start on it, so it went back
board_state = {"version": None, "last_seen": None, "sd": None, "update_failed": None}

# How easily the wake word wakes the board, from 1 (rarely) to 5 (easily), as the board needs it:
# the lowest score of its general model, in %, and the lowest probability of the model trained
# for "nexus" (firmware 2.8.0). The general model gives "nexus" very low scores.
WAKE_THRESHOLDS = {1: 20, 2: 15, 3: 10, 4: 6, 5: 3}
WAKE_CUTOFFS = {1: 95, 2: 90, 3: 80, 4: 70, 5: 50}


def wake_word_error(wake_word, sensitivity):
    if not isinstance(wake_word, str) or not WAKE_WORD_RE.match(wake_word):
        return "La wake word deve avere da 1 a 5 parole, solo lettere senza accenti."
    if not isinstance(sensitivity, int) or sensitivity not in WAKE_CUTOFFS:
        return "La sensibilità deve essere un numero da 1 a 5."
    return None


def city_error(city):
    if not isinstance(city, str) or not 1 <= len(city.strip()) <= 60:
        return "Scrivi il nome della città (massimo 60 caratteri)."
    return None


def wifi_error(ssid, password):
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
        return "Il nome della rete deve avere da 1 a 32 caratteri."
    if not isinstance(password, str) or not (password == "" or 8 <= len(password) <= 63):
        return "La password deve avere da 8 a 63 caratteri (vuota solo per reti aperte)."
    return None


def board_seen(version=None, songs=None):
    """The board has just called: a version check also tells its firmware and its songs (-1: no card)."""
    board_state["last_seen"] = int(time.time())
    if version:
        board_state["version"] = str(version)[:20]
        board_state["sd"] = {"present": songs >= 0, "songs": max(songs, 0)} if isinstance(songs, int) else None


def device_settings_for(config: dict, device_id) -> dict:
    """The "nexus" block of the version-check reply for this device."""
    global last_device_id
    last_device_id = device_id
    nexus = {}
    device = config.get("nexus_device") or {}
    if wake_word := device.get("wake_word"):
        level = device.get("wake_sensitivity", 3)
        nexus = {"wake_word": wake_word, "wake_phonemes": italian_phonemes(wake_word),
                 "wake_threshold": 2 if wake_word == "nexus" else WAKE_THRESHOLDS[level],
                 "wake_cutoff": WAKE_CUTOFFS[level]}
    if pending_wifi.get("device_id") == device_id and "password" in pending_wifi:
        nexus["wifi"] = {"ssid": pending_wifi["ssid"], "password": pending_wifi.pop("password")}
        pending_wifi["delivered_at"] = time.strftime("%H:%M")
    # The server has moved: the old service sends the board to the new one, which it tries before believing it
    home = ((config.get("server") or {}).get("home") or "").rstrip("/")
    here = os.environ.get("RENDER_EXTERNAL_URL")
    if home and here and here != home:
        nexus["server"] = f"{home}/xiaozhi/ota/"
    return nexus


def _github(timeout, signed=True):
    """The address of data/console.yaml on GitHub, its branch and a session, or None without a token."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return None
    repo = os.environ.get("GITHUB_REPO", "RuggM146/nexus-server")
    return f"{GITHUB_API}/repos/{repo}/contents/{SETTINGS_FILE}", os.environ.get("GITHUB_BRANCH", "main"), \
        aiohttp.ClientSession(headers={
            **({"Authorization": f"Bearer {token}"} if signed else {}),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }, timeout=aiohttp.ClientTimeout(total=timeout))


fetch_failed = False  # the running settings may be older than the saved ones: saving would undo those
settings_read = False  # GitHub said what is saved: only then "no board enrolled" can be believed


async def fetch_settings(signed=True):
    """At start-up, before the configuration is read: the settings saved after the last deploy."""
    global fetch_failed, settings_read
    if not (github := _github(timeout=10, signed=signed)):
        return
    fetch_failed = True
    url, branch, session = github
    async with session, session.get(url, params={"ref": branch}) as res:
        if signed and res.status in (401, 403):  # expired token: the repository is public, it can still be read
            return await fetch_settings(signed=False)
        if signed and res.status == 404:  # not signed it could also be a private repository
            fetch_failed, settings_read = False, True  # nothing saved yet
            return
        if res.status != 200:
            raise RuntimeError(f"GitHub answered {res.status}")
        text = base64.b64decode((await res.json())["content"]).decode("utf-8")
    if not isinstance(yaml.safe_load(text), dict):
        raise RuntimeError("the saved settings are not valid")
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        f.write(text)
    fetch_failed, settings_read = False, True


async def token_days_left() -> int | None:
    """Days before GitHub's token ends, 0 when it has; None without a token or without an end."""
    if not (github := _github(timeout=10)):
        return None
    url, branch, session = github
    async with session, session.get(url, params={"ref": branch}) as res:
        if res.status == 401:
            return 0
        ends = res.headers.get("GitHub-Authentication-Token-Expiration")
    return ends and max((datetime.date.fromisoformat(ends[:10]) - datetime.date.today()).days, 0)


async def fetch_until_read(config: dict):
    """GitHub did not answer at start-up: goes on asking, then puts the saved settings in the
    running ones. Without them the enrolled board would stay a stranger until the next restart."""
    while fetch_failed:
        await asyncio.sleep(60)
        try:
            await fetch_settings()
        except Exception:
            continue
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                config.update(merge_configs(config, yaml.safe_load(f) or {}))


async def save_settings(config: dict) -> bool:
    """Writes data/console.yaml; returns True once it is also committed to GitHub.

    Without GITHUB_TOKEN the file is only local, so it lasts until the next restart.
    Raises on GitHub errors: the caller tells the user the change is not permanent.
    """
    if fetch_failed:
        raise RuntimeError("all'avvio GitHub non ha risposto: riavvia il server e riprova")
    text = yaml.safe_dump(extract_settings(config), allow_unicode=True, sort_keys=False)
    os.makedirs("data", exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        f.write(text)

    if not (github := _github(timeout=20)):
        return False
    url, branch, session = github
    async with session:
        async with session.get(url, params={"ref": branch}) as res:
            if res.status == 404:
                current = None  # first save
            elif res.status == 200:
                current = await res.json()
            else:
                raise RuntimeError(f"GitHub ha risposto {res.status} leggendo {SETTINGS_FILE}")
        if current and base64.b64decode(current["content"]).decode("utf-8") == text:
            return True  # unchanged: no commit
        body = {
            "message": "Console: save assistant settings [skip render]",
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if current:
            body["sha"] = current["sha"]
        async with session.put(url, json=body) as res:
            if res.status not in (200, 201):
                detail = (await res.text())[:200]
                raise RuntimeError(f"GitHub ha risposto {res.status}: {detail}")
    return True
