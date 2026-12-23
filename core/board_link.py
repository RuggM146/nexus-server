"""The link with the board: who it is, a copy of its document, and the commands for it.

The board owns the document (alarms, reminders, memories, dates, night, settings) because this server's disk is
wiped at every restart and its repository is public: here it stays in memory only, and is never
logged. The board asks for its commands with POST /xiaozhi/board/sync, which waits up to 25 s for
one; the panel's writes become commands and wait a little for the board's own answer.
"""

import asyncio
import functools
import hashlib
import hmac
import itertools
import json
import re
import time
from datetime import date, timedelta

from aiohttp import web

from core import characters, console_settings
from core.chat_history import forget_chats

KEY_RE = re.compile(r"[0-9a-f]{64}")
PAIRING_S = 10 * 60  # how long "Abbina di nuovo" lets a new board in
POLL_S = 25
CONNECTED_S = 40  # a board that is on asks again within a poll and a few seconds
RESEND_S = 5  # a command not confirmed after this long goes out again: its answer may have been lost
CONFIRM_S = 8  # how long the panel waits for the board to say it is done
COMMAND_LIFE_S = 10 * 60
MAX_COMMANDS = 20

MEMORY_BYTES = 200
REMINDER_BYTES = 160
LABEL_BYTES = 60  # also a date's name and the song of an alarm
DOC_BYTES = 7850
DATES_AHEAD = 7  # days, for the prompt


class Board:
    def __init__(self, config: dict, save):
        self.config = config
        self._save = save  # writes console.yaml; its answer says whether GitHub has it too
        self.saved = None  # whether the enrolment made since the start is on GitHub
        self.refused = None  # the last wrong key, to tell a board that lost its own from a stranger
        self._pairing_until = 0.0
        self.doc = self.rev = None
        self.state, self.seen_at = {}, None
        self._last_sync = self._doc_asked = float("-inf")
        self._waiter = None  # wakes the poll that is waiting
        self._commands = {}
        # From the clock, so a restart never gives again a number the board has already done
        self._ids = itertools.count(int(time.time()))

    # ---- Who is calling

    def verify(self, headers) -> str:
        """"ok", "legacy" (no key: firmware up to 2.10.0, or anybody) or "refused" (a wrong key).
        The first key ever seen is trusted; later ones only while pairing is open in the panel."""
        key = headers.get("X-Nexus-Key", "")
        if not key:
            return "legacy"
        known = self.config.get("nexus_board") or {}
        device_id = headers.get("Device-Id", "")[:40].lower()
        # The key is 256 random bits: its hash can be public and needs neither salt nor slowness
        digest = hashlib.sha256(key.encode()).hexdigest() if KEY_RE.fullmatch(key) else ""
        if known and hmac.compare_digest(digest, known.get("key_sha256", "")):
            return "ok"
        if digest and (self.pairing_left() or (not known and console_settings.settings_read)):
            self._enrol(device_id, digest)
            return "ok"
        if not known:
            return "legacy"  # GitHub was silent at the start: a board may be enrolled there
        self.refused = {"at": int(time.time()), "device_id": device_id, "fingerprint": digest[:8]}
        return "refused"

    def lets_in(self, status: str) -> bool:
        """Until a board is enrolled everybody may talk, or 2.10.0 would be mute before its update."""
        return status == "ok" or not self.config.get("nexus_board")

    def pairing_left(self) -> int:
        return max(0, int(self._pairing_until - time.monotonic()))

    def open_pairing(self):
        self._pairing_until = time.monotonic() + PAIRING_S

    def _enrol(self, device_id, digest):
        self.config["nexus_board"] = {"id": device_id, "key_sha256": digest,
                                      "enrolled_at": time.strftime("%Y-%m-%d %H:%M")}
        self._pairing_until = 0.0
        self.saved = self.refused = None
        self._forget()

        async def save():
            self.saved = (await self._save())["persisted"]

        self._saving = asyncio.create_task(save())  # kept: a task nobody holds can vanish

    def _forget(self):
        """Another board, or one that has become a gift: nothing of before stays, nor a command for later."""
        self.doc = self.rev = None
        self.state = {}
        self._commands.clear()
        self._last_sync = self._doc_asked = float("-inf")

    # ---- The board's poll

    async def handle_sync(self, request: web.Request) -> web.Response:
        if self.verify(request.headers) != "ok":
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return web.json_response({"error": "bad request"}, status=400)
        console_settings.last_device_id = self.config["nexus_board"]["id"]
        return web.json_response(await self.sync(data))

    async def sync(self, data: dict) -> dict:
        self._last_sync, self.seen_at = time.monotonic(), int(time.time())
        if isinstance(data.get("state"), dict):
            self.state = data["state"]
        songs = (self.state.get("sd") or {}).get("songs")
        console_settings.board_seen(data.get("fw"), songs)
        if isinstance(data.get("doc"), dict):
            self.doc, self.rev = _readable(data["doc"]), data.get("rev")
        for result in data.get("results") or []:  # after the document: who waits for them reads it
            command = self._commands.pop(result.get("id"), None)
            if command and not command["done"].done():
                command["done"].set_result((result.get("ok") is True, str(result.get("msg") or "")))
            if command and command["cmd"] == "gift.prepare" and result.get("ok") is True:
                # What this server keeps of the old owner goes too, and it answers at once: the board erases only then
                self._forget()
                forget_chats()
                console_settings.pending_wifi.clear()

        if self._waiter:
            self._waiter.set()  # the newest poll wins: the older one is a dead connection
        waiter = self._waiter = asyncio.Event()
        need_doc = self.doc is None or data.get("rev") != self.rev
        ask_now = need_doc and time.monotonic() - self._doc_asked >= RESEND_S
        deadline = time.monotonic() + POLL_S
        while not (commands := self._due()) and not ask_now and not waiter.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                await asyncio.wait_for(waiter.wait(), min(left, 1))  # 1 s: a command may be due again
            except asyncio.TimeoutError:
                pass
        if self._waiter is not waiter:
            commands, need_doc = [], False
        for command in commands:
            command["sent"] = time.monotonic()
        if need_doc:
            self._doc_asked = time.monotonic()
        return {"commands": [{k: c[k] for k in ("id", "cmd", "args")} for c in commands],
                "need_doc": need_doc, **characters.colors(self.config)}

    def _due(self) -> list:
        now = time.monotonic()
        for old in [i for i, c in self._commands.items() if now - c["made"] > COMMAND_LIFE_S]:
            del self._commands[old]
        return [c for c in self._commands.values() if now - c["sent"] >= RESEND_S]

    def wake(self):
        """Something new for the board: a command or other colours."""
        if self._waiter:
            self._waiter.set()

    # ---- The panel's commands

    def connected(self) -> bool:
        return time.monotonic() - self._last_sync < CONNECTED_S

    def outdated(self) -> bool:
        """A firmware before 3.1: no reminders, dates, sleep sounds nor gift mode."""
        numbers = re.findall(r"\d+", console_settings.board_state["version"] or "")
        return bool(numbers) and [int(n) for n in numbers[:2]] < [3, 1]

    async def run(self, cmd: str, args: dict) -> tuple[int, dict]:
        """Sends a command and tells what the board made of it: HTTP status and answer."""
        if not self.connected():
            return 409, {"success": False, "connected": False,
                         "error": "Nexus non è collegato: non è cambiato niente. Controlla che sia acceso."}
        self._due()  # drops the expired ones
        if len(self._commands) >= MAX_COMMANDS:
            return 429, {"success": False, "connected": True,
                         "error": "Nexus ha già troppi comandi in attesa. Riprova tra poco."}
        done = asyncio.get_running_loop().create_future()
        command_id = next(self._ids)
        command = self._commands[command_id] = {"id": command_id, "cmd": cmd, "args": args, "done": done,
                                                "made": time.monotonic(), "sent": float("-inf")}
        self.wake()
        try:
            ok, message = await asyncio.wait_for(asyncio.shield(done), CONFIRM_S)
        except asyncio.TimeoutError:
            if cmd == "gift.prepare":  # it erases everything: never minutes later, when nobody expects it any more
                command["sent"] = float("inf")
                return 504, {"success": False, "connected": self.connected(),
                             "error": "Nexus non ha risposto. Se non spegne le luci da solo, i tuoi dati ci sono ancora: riprova."}
            return 504, {"success": False, "connected": self.connected(), "pending": True,
                         "error": "Nexus non ha ancora risposto: il comando lo aspetta per 10 minuti."}
        if ok:
            return 200, {"success": True}
        return 400, {"success": False, "connected": True, "error": message or "Nexus non è riuscito a farlo."}

    # ---- What the rest of the server reads

    def memory_prompt(self) -> str | None:
        """The model's <memory> block: the memories, with the numbers its tools need, and the coming dates."""
        doc = self.doc  # once: this runs in the chat's thread
        if doc is None:
            return None
        lines = [f"[{m.get('id')}] {' '.join(m['text'].split())}" for m in doc["memory"]]
        if dates := coming_dates(doc["dates"], date.today()):
            lines += [f"Dates to remember, today and in the next {DATES_AHEAD} days:", *dates]
        return "\n".join(lines).replace("<", "").replace(">", "")  # or a text could close the block and give orders

    def summary(self) -> dict:
        board = self.config.get("nexus_board") or {}
        return {
            "connected": self.connected(), "seen_at": self.seen_at, "fw": console_settings.board_state["version"],
            "outdated": self.outdated(),
            "state": self.state, "settings": self.doc and self.doc["settings"],
            "pairing": {
                "enrolled": bool(board), "settings_read": console_settings.settings_read, "device_id": board.get("id"), "enrolled_at": board.get("enrolled_at"),
                "fingerprint": board.get("key_sha256", "")[:8], "saved": self.saved,
                "open_s": self.pairing_left(), "refused": self.refused,
            },
        }


def _readable(doc: dict) -> dict:
    """Its parts, of the types the server counts on. The values were checked by the board."""
    def items(key):
        return [item for item in doc[key] if isinstance(item, dict)] if isinstance(doc.get(key), list) else []

    def part(key):
        return doc[key] if isinstance(doc.get(key), dict) else {}

    return {"alarms": items("alarms"), "memory": [m for m in items("memory") if isinstance(m.get("text"), str)],
            "reminders": items("reminders"), "dates": items("dates"),
            "night": part("night"), "settings": part("settings")}


def _falls_on(item: dict, day: date) -> bool:
    """29 February counts on the 28th in the years without it."""
    wanted, found = (item.get("m"), item.get("d")), (day.month, day.day)
    return wanted == found or (wanted, found) == ((2, 29), (2, 28)) and (day + timedelta(days=1)).day == 1


def coming_dates(dates: list, today: date) -> list:
    """The yearly dates from today on, a line each, with the age when the year is known."""
    lines = []
    for ahead in range(DATES_AHEAD + 1):
        day = today + timedelta(days=ahead)
        for item in (item for item in dates if _falls_on(item, day)):
            when = "today" if ahead == 0 else "tomorrow" if ahead == 1 else f"{day:%A %d %B}"
            years = day.year - (item.get("y") or day.year)
            lines.append(f"- {when}: {' '.join(str(item.get('name')).split())}" + (f" ({years} years)" if years > 0 else ""))
    return lines


# ---- The panel's requests turned into commands. A ValueError is the answer for the user

def _number(data, key, name, low, high, default=None):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name}: serve un numero da {low} a {high}.")
    return value


def _choice(data, key, name, values, default=None):
    value = data.get(key, default)
    if not any(value is v or (isinstance(v, str) and value == v) for v in values):
        raise ValueError(f"{name}: valore non valido.")
    return value


def _color(data, key, name):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(data.get(key))):
        raise ValueError(f"{name}: valore non valido.")
    return data[key]


def _text(data, key, name, max_bytes, min_bytes=0):
    value = data.get(key, "")
    value = " ".join(value.split()) if isinstance(value, str) else None
    if value is None or not min_bytes <= len(value.encode()) <= max_bytes:
        raise ValueError(f"{name}: " + ("è vuoto." if value == "" else f"troppo lungo: al massimo {max_bytes} caratteri, e quelli accentati contano doppio."))
    return value


def _clock(data, key, name, default=None):
    value = data.get(key, default)
    if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError(f"{name}: serve un'ora come 23:00.")
    return value


ON_OFF = (True, False)


def _id(data, items, name):
    """The number of something that exists."""
    if not any(item.get("id") == data.get("id") for item in items) or isinstance(data.get("id"), bool):
        raise ValueError(f"{name} non c'è più: ricarica la pagina.")
    return data["id"]


def _own_id(data):
    return {"id": _number(data, "id", "Numero", 1, 9999)} if data.get("id") is not None else {}


def _alarm(data: dict) -> dict:
    return {
        **_own_id(data),
        "h": _number(data, "h", "Ora", 0, 23), "m": _number(data, "m", "Minuti", 0, 59),
        "days": _number(data, "days", "Giorni", 0, 127, 0), "on": _choice(data, "on", "Accesa", ON_OFF, True),
        "sound": _choice(data, "sound", "Suono", ("classic", "medium", "soft", "song"), "classic"),
        "song": _text(data, "song", "Canzone", LABEL_BYTES),
        "gradual": _choice(data, "gradual", "Sveglia graduale", ON_OFF, False),
        "label": _text(data, "label", "Etichetta", LABEL_BYTES),
        "morning": _choice(data, "morning", "Domanda del mattino", ON_OFF, False),
    }


def _memory(data: dict) -> dict:
    return {**_own_id(data), "text": _text(data, "text", "Ricordo", MEMORY_BYTES, 1)}


def _reminder(data: dict) -> dict:
    days = _number(data, "days", "Giorni", 0, 127, 0)
    day = "" if days else str(data.get("date"))
    try:
        if not days and not (re.fullmatch(r"\d{4}-\d\d-\d\d", day) and date.fromisoformat(day)):
            raise ValueError
    except ValueError:
        raise ValueError("Giorno: scegli una data, o i giorni in cui si ripete.") from None
    return {
        **_own_id(data), "text": _text(data, "text", "Promemoria", REMINDER_BYTES, 1), "date": day,
        "h": _number(data, "h", "Ora", 0, 23), "m": _number(data, "m", "Minuti", 0, 59),
        "days": days, "on": _choice(data, "on", "Acceso", ON_OFF, True),
    }


def _is_over(reminder: dict) -> bool:
    return bool(reminder["date"]) and "{date}T{h:02}:{m:02}".format(**reminder) <= time.strftime("%Y-%m-%dT%H:%M")


def _date(data: dict) -> dict:
    result = {
        **_own_id(data), "name": _text(data, "name", "Nome", LABEL_BYTES, 1),
        "d": _number(data, "d", "Giorno", 1, 31), "m": _number(data, "m", "Mese", 1, 12),
        "y": _number(data, "y", "Anno", 1900, 2100) if data.get("y") else 0,
    }
    try:
        date(result["y"] or 2000, result["m"], result["d"])  # 2000 had a 29 February
    except ValueError:
        raise ValueError("Questo giorno non esiste: controlla giorno, mese e anno.") from None
    return result


def _night(data: dict) -> dict:
    return {
        "on": _choice(data, "on", "Modalità notte", ON_OFF, False),
        "start": _clock(data, "start", "Inizio", "23:00"), "end": _clock(data, "end", "Fine", "07:00"),
        "volume": _number(data, "volume", "Volume di notte", 0, 100, 30),
        "leds": _choice(data, "leds", "Luci di notte", ("dim", "off"), "dim"),
    }


def _settings(data: dict) -> dict:
    checks = {
        "alarm_volume": lambda: _number(data, "alarm_volume", "Volume delle sveglie", 0, 100),
        "led_music": lambda: _choice(data, "led_music", "Luci a tempo di musica", ON_OFF),
        "led_show": lambda: _choice(data, "led_show", "Spettacolo di luci", ("character", "color", "rainbow")),
        "led_color": lambda: _color(data, "led_color", "Colore delle luci"),
        "interrupt": lambda: _choice(data, "interrupt", "Interruzione a voce", ON_OFF),
    }
    settings = {key: check() for key, check in checks.items() if key in data}
    if not settings:
        raise ValueError("Nessuna impostazione da salvare.")
    return settings


def _doc_of(board: Board) -> dict:
    if board.doc is None:
        raise ValueError("Nexus non ha ancora mandato i suoi dati: riprova tra qualche secondo.")
    return board.doc


def _needs_31(board: Board):
    if board.outdated():
        raise ValueError("Serve il firmware 3.1.")


def _new_alarm(alarm: dict) -> bool:
    """What an older board would refuse as not valid (a song), or drop without a word (gradual)."""
    return alarm["gradual"] or alarm["sound"] == "song"


# The lists of the document: what makes an item of each, how to call one that is gone, how many fit
LISTS = {
    "alarms": (_alarm, "Questa sveglia", 10), "memory": (_memory, "Questo ricordo", 40),
    "reminders": (_reminder, "Questo promemoria", 20), "dates": (_date, "Questa data", 30),
}


def save_item(part: str, board: Board, data: dict):
    make, name, most = LISTS[part]
    if part in ("reminders", "dates"):
        _needs_31(board)
    items = _doc_of(board)[part]
    if data.get("id") is not None:  # a switch sends only what it changes
        _id(data, items, name)
        data = {**next(i for i in items if i.get("id") == data["id"]), **data}
    elif len(items) >= most:
        raise ValueError(f"Ce ne stanno al massimo {most}: prima cancella qualcosa.")
    item = make(data)
    if part == "alarms" and _new_alarm(item):
        _needs_31(board)
    if part == "reminders" and item["on"] and _is_over(item):
        raise ValueError("Quel momento è già passato: scegli un altro giorno o un'altra ora.")
    return f"{part}.save", item


def delete_item(part: str, board: Board, data: dict):
    return f"{part}.delete", {"id": _id(data, _doc_of(board)[part], LISTS[part][1])}


def restore(board: Board, data: dict):
    doc = data.get("doc")
    if not isinstance(doc, dict):
        raise ValueError("Questo file non è una copia dei dati di Nexus.")
    doc = _readable(doc)
    if any(len(doc[part]) > most for part, (_, _, most) in LISTS.items()):
        raise ValueError("La copia contiene troppe cose: sveglie, promemoria, ricordi o date.")
    doc = {**{part: [make(item) for item in doc[part]] for part, (make, _, _) in LISTS.items()},
           "night": _night(doc["night"]), "settings": _settings(doc["settings"]) if doc["settings"] else {}}
    if doc["reminders"] or doc["dates"] or any(map(_new_alarm, doc["alarms"])):
        _needs_31(board)
    for reminder in doc["reminders"]:
        reminder["on"] = reminder["on"] and not _is_over(reminder)
    if len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()) > DOC_BYTES:
        raise ValueError("La copia è troppo grande per la memoria di Nexus.")
    return "doc.restore", {"doc": doc}


MUSIC_MODE = {"shuffle": ("Casuale", ON_OFF), "repeat": ("Ripeti", ("off", "one", "all"))}


def music(board: Board, data: dict):
    action = _choice(data, "action", "Comando", ("play", "next", "previous", "pause", "resume", "stop", "mode", "stop_in"))
    if action == "stop_in":
        return "audio.stop_in", {"minutes": _number(data, "minutes", "Minuti", 0, 600)}
    if action not in ("play", "mode"):
        return f"music.{action}", {}
    args = {key: _choice(data, key, name, values) for key, (name, values) in MUSIC_MODE.items() if key in data}
    if action == "play" and data.get("query"):
        args["query"] = _text(data, "query", "Titolo", 100)
    if action == "mode" and not args:
        raise ValueError("Scegli casuale o ripeti.")
    return f"music.{action}", args


def sleep(board: Board, data: dict):
    _needs_31(board)
    if _choice(data, "action", "Comando", ("play", "stop")) == "stop":
        return "sleep.stop", {}
    return "sleep.play", {"sound": _choice(data, "sound", "Suono", ("rain", "waves", "noise")),
                          "minutes": _number(data, "minutes", "Minuti", 5, 180, 30)}


def gift(board: Board, data: dict):
    _needs_31(board)
    if data.get("confirm") != "REGALO":
        raise ValueError("Per confermare scrivi REGALO, tutto maiuscolo.")
    return "gift.prepare", {"wifi": _choice(data, "wifi", "Wi-Fi", ON_OFF)}


# Path -> how its body becomes a command. The panel's page reads the result with a GET
COMMAND_ROUTES = {
    **{f"/api/{part}": functools.partial(save_item, part) for part in LISTS},
    **{f"/api/{part}/delete": functools.partial(delete_item, part) for part in LISTS},
    "/api/alarms/stop": lambda board, data: ("alarm.stop", {}),
    "/api/memory/clear": lambda board, data: ("memory.clear", {}),
    "/api/night": lambda board, data: ("night.set", _night({**_doc_of(board)["night"], **data})),
    "/api/music": music,
    "/api/sleep": sleep,
    "/api/gift": gift,
    "/api/board/settings": lambda board, data: ("settings.set", _settings(data)),
    "/api/board/volume": lambda board, data: ("volume.set", {"volume": _number(data, "volume", "Volume", 0, 100)}),
    "/api/restore": restore,
}
