"""Web Console settings that must survive Render restarts.

Render Free wipes the disk at every spin-down, restart and deploy. The console
writes the few values it edits (personality prompt, LLM model/temperature/max
tokens, TTS voice) to data/console.yaml and, when GITHUB_TOKEN is set, commits
that file to the repository: Render redeploys on the push, so every later
instance starts with it (config_loader merges it over data/.config.yaml).

API keys are never written here: the repository is public.
"""

import base64
import os
import re
import time

import aiohttp
import yaml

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
        settings["TTS"] = {tts_name: {"voice": tts["voice"]}}
    if "nexus_device" in config:
        settings["nexus_device"] = config["nexus_device"]
        settings["wakeup_words"] = config.get("wakeup_words", [])
    return settings


# ---- Board settings, delivered with the board's next version check (core/api/ota_handler.py)

WAKE_WORD_RE = re.compile(r"^[a-z]+( [a-z]+){0,4}$")  # English words: the on-board model spells them

# The Wi-Fi password is a secret: kept in memory only (never in console.yaml, the repository is
# public) until the board it was meant for collects it, then dropped.
pending_wifi: dict = {}
last_device_id = None  # board that last checked in: the Wi-Fi goes to it only


def wake_word_error(wake_word, threshold):
    if not isinstance(wake_word, str) or not WAKE_WORD_RE.match(wake_word):
        return "La wake word deve avere da 1 a 5 parole inglesi, solo lettere minuscole."
    if not isinstance(threshold, int) or not 5 <= threshold <= 50:
        return "La soglia deve essere un numero intero tra 5 e 50."
    return None


def wifi_error(ssid, password):
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
        return "Il nome della rete deve avere da 1 a 32 caratteri."
    if not isinstance(password, str) or not (password == "" or 8 <= len(password) <= 63):
        return "La password deve avere da 8 a 63 caratteri (vuota solo per reti aperte)."
    return None


def device_settings_for(config: dict, device_id) -> dict:
    """The "nexus" block of the version-check reply for this device."""
    global last_device_id
    last_device_id = device_id
    nexus = dict(config.get("nexus_device") or {})
    if pending_wifi.get("device_id") == device_id and "password" in pending_wifi:
        nexus["wifi"] = {"ssid": pending_wifi["ssid"], "password": pending_wifi.pop("password")}
        pending_wifi["delivered_at"] = time.strftime("%H:%M")
    return nexus


async def save_settings(config: dict) -> bool:
    """Writes data/console.yaml; returns True once it is also committed to GitHub.

    Without GITHUB_TOKEN the file is only local, so it lasts until the next restart.
    Raises on GitHub errors: the caller tells the user the change is not permanent.
    """
    text = yaml.safe_dump(extract_settings(config), allow_unicode=True, sort_keys=False)
    os.makedirs("data", exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        f.write(text)

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return False
    repo = os.environ.get("GITHUB_REPO", "RuggM146/xiaozhi-server")
    branch = os.environ.get("GITHUB_BRANCH", "main")
    url = f"{GITHUB_API}/repos/{repo}/contents/{SETTINGS_FILE}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with aiohttp.ClientSession(
        headers=headers, timeout=aiohttp.ClientTimeout(total=20)
    ) as session:
        async with session.get(url, params={"ref": branch}) as res:
            if res.status == 404:
                current = None  # first save
            elif res.status == 200:
                current = await res.json()
            else:
                raise RuntimeError(f"GitHub ha risposto {res.status} leggendo {SETTINGS_FILE}")
        if current and base64.b64decode(current["content"]).decode("utf-8") == text:
            return True  # unchanged: no commit, no redeploy
        body = {
            "message": "Console: save assistant settings",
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
