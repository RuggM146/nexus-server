"""The HTTPS connections to the services that listen and answer, shared by everybody."""
import functools
import ssl

import httpx

from core import quota

# Loading the certificates takes 0.3 s of CPU on a PC and ten times more on Render, and edge_tts does it
# twice while it is imported: once, for its connections and for all the others
_load = ssl.create_default_context
ssl.create_default_context = functools.lru_cache(_load)
try:
    from edge_tts.communicate import _SSL_CTX as SSL
finally:
    ssl.create_default_context = _load

# By default a connection idle for 5 s is closed: every question paid for a new one
CLIENT = httpx.Client(verify=SSL, limits=httpx.Limits(max_connections=20, keepalive_expiry=120),
                      event_hooks={"response": [quota.httpx_hook]})
