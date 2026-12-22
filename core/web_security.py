"""Security helpers for the Web Console (core/unified_server.py).

- API keys can come from environment variables instead of data/.config.yaml,
  so they never need to be committed to the (public) repository.
- GET /api/config never returns secrets in clear text.
- Every /api/* route requires the WEB_ADMIN_TOKEN (header X-Admin-Token).
  Without a configured token, /api/* is only reachable from localhost.
"""

import copy
import hmac
import ipaddress
import os
from typing import Any, Dict, List, Tuple

from aiohttp import web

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


def check_admin(request: web.Request):
    """Returns None if allowed, otherwise the error response to send."""
    expected = os.environ.get(ADMIN_TOKEN_ENV, "").strip()
    if not expected:
        if _is_loopback_request(request):
            return None
        return web.json_response(
            {
                "error": "admin_token_not_configured",
                "reply": f"Console bloccata: imposta la variabile d'ambiente {ADMIN_TOKEN_ENV} sul server.",
            },
            status=403,
        )
    given = request.headers.get(ADMIN_TOKEN_HEADER, "")
    if given and hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
        return None
    return web.json_response(
        {"error": "unauthorized", "reply": "Token amministratore mancante o errato."},
        status=401,
    )


@web.middleware
async def admin_api_middleware(request: web.Request, handler):
    if request.path.startswith("/api/") and request.method != "OPTIONS":
        denied = check_admin(request)
        if denied is not None:
            return denied
    return await handler(request)
