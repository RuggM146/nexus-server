"""How much of the free plans is left, only from what the services themselves say.

Groq writes its limits in the headers of every answer: requests are per day, tokens per minute.
Google says nothing until it refuses (429), so for Gemini there is only our own count since the
start and what the last refusal said. Memory only; the instances of the models come and go, so
it lives in the module.
"""

import json
import os
import re
import threading
import time

STARTED_AT = int(time.time())
_seen = {}  # model -> what is known
_lock = threading.Lock()  # the answers arrive in worker threads

_UNITS = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}


def _seconds(text) -> float | None:
    """"2m59.56s" -> 179.56"""
    parts = re.findall(r"([\d.]+)(ms|h|m|s)", text or "")
    return sum(float(n) * _UNITS[unit] for n, unit in parts) if parts else None


def _limits(headers, what, now) -> dict | None:
    limit, left = headers.get(f"x-ratelimit-limit-{what}"), headers.get(f"x-ratelimit-remaining-{what}")
    if not (limit or "").isdigit() or not (left or "").isdigit():
        return None
    reset = _seconds(headers.get(f"x-ratelimit-reset-{what}"))
    return {"limit": int(limit), "remaining": int(left),
            "reset_at": None if reset is None else round(now + reset)}


def _refusal(body, headers, now) -> dict:
    """What a 429 says. Google's body can come inside a list and without details."""
    try:
        body = json.loads(body)
        error = (body[0] if isinstance(body, list) else body)["error"]
    except (ValueError, LookupError, TypeError):
        error = {}
    error = error if isinstance(error, dict) else {}
    details = [d for d in error.get("details") or [] if isinstance(d, dict)]
    violation = next((v for d in details for v in d.get("violations") or []), {})
    retry = next((d["retryDelay"] for d in details if "retryDelay" in d), None) or headers.get("retry-after")
    quota_id, value = violation.get("quotaId") or "", str(violation.get("quotaValue") or "")
    return {
        "at": round(now), "message": str(error.get("message") or "")[:300],
        "period": "day" if "PerDay" in quota_id else "minute" if "PerMinute" in quota_id else None,
        "limit": int(value) if value.isdigit() else None, "retry_after": retry and str(retry)[:20],
    }


def note(model: str, status: int, headers, body=None):
    """One answer of a service, good or bad; body only for a 429."""
    now = time.time()
    with _lock:
        known = _seen.setdefault(model, {"count": 0, "seen_at": None, "requests": None, "tokens": None, "refused": None})
        known["count"] += 1
        known["seen_at"] = round(now)
        for what in ("requests", "tokens"):
            known[what] = _limits(headers, what, now) or known[what]
        if status == 429:
            known["refused"] = _refusal(body, headers, now)


def httpx_hook(response):
    """For the language models: sees every answer, also of the slower model that nobody waited for."""
    try:
        if response.status_code == 429:
            response.read()  # never on a good answer: it is a stream still arriving
        note(json.loads(response.request.content)["model"], response.status_code, response.headers,
             response.text if response.status_code == 429 else None)
    except Exception:
        pass  # a count must never cost an answer


def report(config: dict) -> dict:
    """Every model in use, also those not asked yet (seen_at null: nothing is known)."""
    selected = config.get("selected_module", {})
    asr = config.get("ASR", {}).get(selected.get("ASR")) or {}
    llm = config.get("LLM", {}).get(selected.get("LLM")) or {}
    heard_by, backup = asr.get("chat_backup") or {}, llm.get("backup") or {}
    in_use = [("risposte", llm.get("model_name"), llm.get("base_url")),
              ("risposte di riserva", backup.get("model_name"), backup.get("base_url")),
              *(("ascolto", name, asr.get("base_url")) for name in [asr.get("model_name"), *(asr.get("backup_models") or [])]),
              ("ascolto", heard_by.get("model_name"), heard_by.get("url"))]
    models = {}
    for use, name, url in in_use:
        if name:
            entry = models.setdefault(name, {"model": name, "service": "groq" if "groq.com" in (url or "") else "gemini"
                                             if "googleapis.com" in (url or "") else None, "uses": []})
            if use not in entry["uses"]:
                entry["uses"].append(use)
    empty = {"count": 0, "seen_at": None, "requests": None, "tokens": None, "refused": None}
    with _lock:
        return {"since": STARTED_AT, "models": [{**m, **_seen.get(name, empty)} for name, m in models.items()]}


def _number_in(path) -> int | None:
    try:
        with open(path) as f:
            text = f.read().strip()
        return int(text) if text.isdigit() else None
    except OSError:
        return None


def _size(folder) -> int:
    total = 0
    for path, _, names in os.walk(folder):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(path, name))
            except OSError:
                pass  # removed meanwhile
    return total


def server_facts() -> dict:
    """Memory of our process, limit of its container and size of our files. Not the disk: it is the host's, shared with others."""
    import psutil

    limit = _number_in("/sys/fs/cgroup/memory.max") or _number_in("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if limit and limit > 2**40:  # "no limit", written as a huge number
        limit = None
    return {"memory_bytes": psutil.Process().memory_info().rss, "memory_limit_bytes": limit, "files_bytes": _size(os.getcwd()),
            "temporary_bytes": _size("tmp"), "started_at": STARTED_AT}
