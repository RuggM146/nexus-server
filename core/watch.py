"""Tells the maker, who is not there, that Nexus needs attention. healthchecks.io writes to the maker when a signal
says "fail" or does not come: also when this server is dead. Only with HEALTHCHECKS_KEY (the "ping key" of its project)."""
import asyncio
import os
import re
from datetime import date, datetime

import aiohttp

from config.logger import setup_logging
from core import console_settings, models, quota

TAG = __name__
logger = setup_logging()

EVERY_S = 6 * 3600
WARN_DAYS = 60
RETIREMENTS = {  # the pages where the services say which models end, and when
    "gemini": "https://ai.google.dev/gemini-api/docs/deprecations.md.txt",
    "groq": "https://console.groq.com/docs/deprecations.md",
}
unread = {}  # service -> times in a row its page could not be read
_known = {}  # the last good answer of each page and of GitHub: a hiccup must not look like a solution
IN_A_ROW = 3  # failures: one or two can be the network
SAY = {
    "voice": "Il servizio della voce non risponde: Nexus non riesce a parlare.",
    "answers": "Nessun modello risponde: Nexus dice solo che ha un problema.",
    "listening": "Nessun servizio trascrive la voce: Nexus non capisce le domande.",
}
_failures = {}  # one of SAY -> times in a row


def tell(what, works):
    """Whoever uses a service says here how it went."""
    _failures[what] = 0 if works else _failures.get(what, 0) + 1


def end_dates(page: str) -> dict:
    """{model: its last day}, from the tables of either page: model first, day of the end before the replacement."""
    ends = {}
    for row in re.split(r"<tr>|\n(?=\|)", page):
        cells = [c.strip().strip("`") for c in re.split(r"</?t[dh]>|\|", row) if c.strip()]
        days = []
        for cell in cells[1:]:
            for form in ("%B %d, %Y", "%m/%d/%y"):
                try:
                    days.append(datetime.strptime(cell, form).date())
                except ValueError:
                    pass
        if days and (len(days) == 2 or "/" in cells[1]):  # Google writes the day of birth too
            ends[cells[0]] = days[-1]
    return ends


async def _page(url) -> str:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30),
                                     headers={"User-Agent": "info-client/1.0"}) as session, session.get(url) as res:
        return await res.text() if res.status == 200 else ""


async def _retirements(config):
    """The models that are about to end, and the pages that cannot be read."""
    found, lost, in_use = [], [], quota.report(config)["models"]
    for service, url in RETIREMENTS.items():
        try:
            ends = end_dates(await _page(url))
        except Exception:
            ends = {}
        unread[service] = 0 if ends else unread.get(service, 0) + 1
        ends = _known[service] = ends or _known.get(service, {})
        if unread[service] >= 3:  # not at the first: the network has its moments
            lost.append(f"Non riesco più a leggere quando finiscono i modelli di {service}: {url}")
        for m in in_use:
            end = m["service"] == service and ends.get(m["model"])
            if end and (end - date.today()).days <= WARN_DAYS:
                found.append(f"Il modello {m['model']} ({', '.join(m['uses'])}) viene spento il {end:%d/%m/%Y}: va scelto il successore.")
    return found, lost


async def look(config) -> dict:
    """What the maker has to do, for each signal. One signal for all would hide the second problem:
    healthchecks.io writes only when a signal changes."""
    ending, lost = await _retirements(config)
    keys = [f"{name} non accetta più la chiave: ne serve una nuova su Render." for name in models.locked()]
    try:
        _known["github"] = await console_settings.token_days_left()
    except Exception as e:
        logger.bind(tag=TAG).warning(f"GitHub's token was not checked: {e!r}")
    days = _known.get("github")
    if days is not None and days <= WARN_DAYS:
        keys.append(f"L'accesso a GitHub scade tra {days} giorni: poi le impostazioni non si salvano più." if days > 0
                    else "L'accesso a GitHub è scaduto: le impostazioni non si salvano più.")
    names = str((config.get("LLM"), config.get("ASR")))
    return {
        "nexus-acceso": ["PROVA: avviso finto mandato dal server di Nexus. Non c'è niente di rotto."],  # its silence is the news
        "nexus-non-funziona": [SAY[what] for what, times in _failures.items() if times >= IN_A_ROW],
        "nexus-modelli-spenti": [f"Il modello {name} non risponde più: al suo posto risponde il successivo."
                                 for name in models.missing() if f"'{name}'" in names],  # not one tried once in the panel
        "nexus-modelli-in-scadenza": ending,
        "nexus-chiavi": keys,
        "nexus-pagine-dei-modelli": lost,
    }


async def signal(key, config):
    to_do = await look(config)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        for check, found in to_do.items():
            # The others are born with their first problem: a dead server is then one alarm, not six
            born = bool(found) or check == "nexus-acceso"
            url = f"https://hc-ping.com/{key}/{check}{'/fail' * bool(found)}{'?create=1' * born}"
            async with session.post(url, data="\n".join(found).encode()) as res:
                if res.status not in (200, 201) and (born or res.status != 404):
                    raise RuntimeError(f"healthchecks.io answered {res.status}")
    logger.bind(tag=TAG).info(f"Signals sent, to do: {[check for check, found in to_do.items() if found]}")


async def run(config):
    key = os.environ.get("HEALTHCHECKS_KEY", "").strip()
    if not key:
        logger.bind(tag=TAG).warning("HEALTHCHECKS_KEY is missing: nobody is told when something breaks")
    while key:
        await asyncio.sleep(60)  # first the board: after a start everything is slow
        try:
            await signal(key, config)
        except Exception as e:
            logger.bind(tag=TAG).warning(f"No signal: {type(e).__name__}")  # never its text: the address holds the key
        await asyncio.sleep(EVERY_S)
