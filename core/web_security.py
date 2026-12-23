"""Security helpers for the Web Console (core/unified_server.py).

- API keys can come from environment variables instead of data/.config.yaml,
  so they never need to be committed to the (public) repository.
- GET /api/config never returns secrets in clear text.
- Every /api/* route requires the panel's session (a signed cookie, given by POST /api/login
  for the WEB_ADMIN_TOKEN) or, for scripts, the token itself in the header X-Admin-Token.
  Without a configured token, /api/* is only reachable from localhost.
"""

import asyncio
import copy
import functools
import hashlib
import hmac
import ipaddress
import os
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import urlsplit

from aiohttp import web

from core import console_settings

ADMIN_TOKEN_ENV = "WEB_ADMIN_TOKEN"
ADMIN_TOKEN_HEADER = "X-Admin-Token"

# Prefix that marks a masked secret in GET /api/config. A value that starts
# with it is never written back by POST /api/config.
MASK_PREFIX = "••••"

# Config keys whose values are credentials.
SECRET_KEY_NAMES = {
    "api_key",
    "access_token",
    "access_key_id",
    "access_key_secret",
    "secret_key",
    "secret",
    "token",
    "password",
    "auth_key",
    "appkey",
    "app_key",
    "api_secret",
}

# Environment variable -> config paths it fills.
ENV_SECRET_PATHS: Dict[str, List[Tuple[str, ...]]] = {
    "GEMINI_API_KEY": [("LLM", "GeminiLLM", "api_key"), ("ASR", "GroqASR", "chat_backup", "api_key")],
    "GROQ_API_KEY": [("ASR", "GroqASR", "api_key"), ("LLM", "GeminiLLM", "backup", "api_key")],
    "TAVILY_API_KEY": [("plugins", "web_search", "api_key")],
}


def _get_path(config: Dict[str, Any], path: Tuple[str, ...]):
    node: Any = config
    for key in path[:-1]:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, dict) else None


def apply_env_secrets(config: Dict[str, Any]) -> Dict[str, Any]:
    """Fills secrets from environment variables (they override the YAML)."""
    for env_name, paths in ENV_SECRET_PATHS.items():
        value = os.environ.get(env_name, "").strip()
        if not value:
            continue
        for path in paths:
            parent = _get_path(config, path)
            if parent is not None:
                parent[path[-1]] = value
    return config


def strip_env_secrets(config: Dict[str, Any]) -> Dict[str, Any]:
    """Returns a copy safe to save to disk: secrets that come from the
    environment are blanked so they are never written to data/.config.yaml."""
    clean = copy.deepcopy(config)
    for env_name, paths in ENV_SECRET_PATHS.items():
        value = os.environ.get(env_name, "").strip()
        if not value:
            continue
        for path in paths:
            parent = _get_path(clean, path)
            if parent is not None and parent.get(path[-1]) == value:
                parent[path[-1]] = ""
    return clean


def is_masked(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(MASK_PREFIX)


def _mask_value(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return value
    tail = value[-4:] if len(value) >= 12 else ""
    return MASK_PREFIX + tail


def mask_secrets(data: Any) -> Any:
    """Deep copy of the config with every credential masked."""
    if isinstance(data, dict):
        return {
            k: (_mask_value(v) if str(k).lower() in SECRET_KEY_NAMES and not isinstance(v, (dict, list)) else mask_secrets(v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [mask_secrets(v) for v in data]
    return data


def _is_loopback_request(request: web.Request) -> bool:
    if request.headers.get("X-Forwarded-For"):
        return False
    try:
        return ipaddress.ip_address(request.remote or "").is_loopback
    except ValueError:
        return False


# Request headers that must never reach the logs or the conversation's code
SECRET_HEADERS = {"x-nexus-key", "x-admin-token", "authorization", "cookie"}


def _token() -> str:
    return os.environ.get(ADMIN_TOKEN_ENV, "").strip()


# ---- Wrong passwords: each one makes every further try slower, with no lockout: anyone can
# send wrong passwords, and that must not keep the owner out

GUESS_MAX_WAIT_S = 10
GUESSES_AT_ONCE = 5  # for each address: a flood of tries must not take the owner's place
# shortcut: somebody with many addresses can still fill this, group them by network if it ever happens
GUESSES_IN_ALL = 200
_guesses = {"failed": 0, "last": 0.0, "waiting": []}  # waiting: the addresses


def _caller(request: web.Request) -> str:
    # Cloudflare, in front of Render, writes this itself; X-Forwarded-For keeps what the client put there
    return request.headers.get("CF-Connecting-IP") or request.remote or ""


async def right_password(request: web.Request, given: str) -> bool | None:
    """None: too many tries are already waiting for their answer."""
    if time.monotonic() - _guesses["last"] > 15 * 60:
        _guesses["failed"] = 0
    if _guesses["failed"]:
        caller, waiting = _caller(request), _guesses["waiting"]
        if waiting.count(caller) >= GUESSES_AT_ONCE or len(waiting) >= GUESSES_IN_ALL:
            return None
        waiting.append(caller)
        try:  # before looking at the password: the right one must not answer sooner than the wrong ones
            await asyncio.sleep(min(GUESS_MAX_WAIT_S, 0.5 * 2 ** min(_guesses["failed"] - 1, 5)))
        finally:
            waiting.remove(caller)
    right = hmac.compare_digest(given.encode("utf-8", "replace"), _token().encode("utf-8"))
    if right:
        _guesses["failed"] = 0
    else:
        _guesses["failed"] += 1
        _guesses["last"] = time.monotonic()
    return right


# ---- The panel's session: a cookie "issued.counter.signature". The counter is saved in
# console.yaml ("panel_session"): raising it signs every device out

CONFIG = web.AppKey("config", dict)
SESSION_S = 90 * 24 * 3600
SESSION_RENEW_S = 24 * 3600
STARTED = int(time.time())


@functools.lru_cache(maxsize=2)
def _session_key(token: str) -> bytes:
    # scrypt is slow on purpose: a stolen cookie must not help to guess a short password
    return hashlib.scrypt(token.encode("utf-8"), salt=b"nexus panel session", n=2**14, r=8, p=1)


def _cookie_name(request: web.Request) -> str:
    # The browser accepts the __Host- prefix only over https: local tests go without
    return "nexus" if _is_loopback_request(request) else "__Host-nexus"


def _session_counter(request: web.Request) -> int:
    return (request.app[CONFIG].get("panel_session") or {}).get("counter", 0)


def _sign(issued, counter) -> str:
    return hmac.new(_session_key(_token()), f"{issued}.{counter}".encode(), hashlib.sha256).hexdigest()


def session_age(request: web.Request) -> int | None:
    """Seconds since the request's session cookie was made; None if there is no valid one."""
    parts = request.cookies.get(_cookie_name(request), "").split(".")
    if not _token() or len(parts) != 3 or not all(p.isascii() for p in parts) or not parts[0].isdigit():
        return None
    issued, counter, signature = parts
    if not hmac.compare_digest(signature, _sign(issued, counter)) or counter != str(_session_counter(request)):
        return None
    if console_settings.fetch_failed and int(issued) < STARTED:
        return None  # the counter may be an old one: this cookie may have been signed out since
    age = int(time.time()) - int(issued)
    return age if age < SESSION_S else None


def start_session(request: web.Request, response: web.StreamResponse):
    name, issued, counter = _cookie_name(request), int(time.time()), _session_counter(request)
    response.set_cookie(name, f"{issued}.{counter}.{_sign(issued, counter)}", max_age=SESSION_S, path="/",
                        httponly=True, secure=name.startswith("__Host-"), samesite="Lax")


def end_session(request: web.Request, response: web.StreamResponse):
    name = _cookie_name(request)
    response.del_cookie(name, path="/", httponly=True, secure=name.startswith("__Host-"), samesite="Lax")


def refusal(status: int, error: str, reply: str) -> web.Response:
    return web.json_response({"success": False, "error": error, "reply": reply}, status=status)


def not_configured() -> web.Response:
    return refusal(403, "admin_token_not_configured",
                   f"Console bloccata: imposta la variabile d'ambiente {ADMIN_TOKEN_ENV} sul server.")


async def check_admin(request: web.Request):
    """Returns None if allowed, otherwise the error response to send."""
    if not _token():
        return None if _is_loopback_request(request) else not_configured()
    if session_age(request) is not None:
        return None
    given = request.headers.get(ADMIN_TOKEN_HEADER, "")
    if given and await right_password(request, given):
        return None
    return refusal(401, "unauthorized", "Accesso scaduto o password errata: entra di nuovo.")


def _foreign_write(request: web.Request) -> bool:
    """A write sent by another site's page with the owner's cookie (CSRF)."""
    if request.method in ("GET", "HEAD"):
        return False
    origin = request.headers.get("Origin")
    if origin is None:  # browsers always send it with a cookie; scripts use the header
        return session_age(request) is not None and ADMIN_TOKEN_HEADER not in request.headers
    return urlsplit(origin).netloc != request.host


@web.middleware
async def admin_api_middleware(request: web.Request, handler):
    if request.path != "/" and not request.path.startswith("/api/"):
        return await handler(request)
    if _foreign_write(request):
        return refusal(403, "wrong_origin", "Richiesta rifiutata: arriva da un'altra pagina.")
    if request.path != "/api/login":
        denied = await check_admin(request)
        if denied is not None and request.path != "/":
            return denied
        request["admin"] = denied is None  # "/" has two pages
    response = await handler(request)
    if request.method == "GET" and request.path != "/" and response.status == 200:
        # An open panel asks for the same things every few seconds: what has not changed is not sent again
        tag = hashlib.sha256(response.body).hexdigest()[:32]
        if any(known.value == tag for known in request.if_none_match or ()):
            response = web.Response(status=304)
        response.etag = tag
    age = session_age(request)
    if age is not None and age > SESSION_RENEW_S and not response.cookies:
        start_session(request, response)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
