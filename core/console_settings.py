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
    return settings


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
