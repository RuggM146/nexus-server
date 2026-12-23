"""Shared by the tools that read public services on the web."""

from datetime import date

import httpx

from core.http_client import SSL

MAX_S = 6  # for a whole tool, all its requests together: the user is waiting in silence

DAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto",
          "settembre", "ottobre", "novembre", "dicembre"]


def web_client(timeout=MAX_S):
    return httpx.AsyncClient(verify=SSL, timeout=timeout, follow_redirects=True,
                             headers={"User-Agent": "info-client/1.0"})


def italian_date(day):
    """«2 gennaio», with the year only when it is not this one."""
    return (f"{'primo' if day.day == 1 else day.day} {MONTHS[day.month - 1]}"
            + (f" {day.year}" if day.year != date.today().year else ""))
