"""The HTTPS connections to the services that listen and answer, shared by everybody."""
import httpx
# Loading the certificates takes 0.25 s of CPU on a PC and 2 s on Render: edge_tts has already done it
from edge_tts.communicate import _SSL_CTX as SSL

from core import quota

# By default a connection idle for 5 s is closed: every question paid for a new one
CLIENT = httpx.Client(verify=SSL, limits=httpx.Limits(max_connections=20, keepalive_expiry=120),
                      event_hooks={"response": [quota.httpx_hook]})
