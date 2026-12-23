"""The link with the board: who it is, a copy of its document, and the commands for it.

The board owns the document (alarms, memories, night, settings) because this server's disk is
wiped at every restart and its repository is public: here it stays in memory only, and is never
logged. The board asks for its commands with POST /xiaozhi/board/sync, which waits up to 25 s for
one; the panel's writes become commands and wait a little for the board's own answer.
"""

import asyncio
import hashlib
import hmac
import itertools
import json
import re
import time

from aiohttp import web

from core import characters, console_settings

KEY_RE = re.compile(r"[0-9a-f]{64}")
PAIRING_S = 10 * 60  # how long "Abbina di nuovo" lets a new board in
POLL_S = 25
CONNECTED_S = 40  # a board that is on asks again within a poll and a few seconds
RESEND_S = 5  # a command not confirmed after this long goes out again: its answer may have been lost
CONFIRM_S = 8  # how long the panel waits for the board to say it is done
COMMAND_LIFE_S = 10 * 60
MAX_COMMANDS = 20

MAX_ALARMS = 10
MAX_MEMORIES = 40
MEMORY_BYTES = 200
LABEL_BYTES = 60
DOC_BYTES = 6000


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
        self.saved = self.refused = self.doc = self.rev = None
        self.state = {}
        self._commands.clear()  # they were for the other board

        async def save():
            self.saved = (await self._save())["persisted"]

        self._saving = asyncio.create_task(save())  # kept: a task nobody holds can vanish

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
        self._commands[command_id] = {"id": command_id, "cmd": cmd, "args": args, "done": done,
                                      "made": time.monotonic(), "sent": float("-inf")}
        self.wake()
        try:
            ok, message = await asyncio.wait_for(asyncio.shield(done), CONFIRM_S)
        except asyncio.TimeoutError:
            return 504, {"success": False, "connected": self.connected(), "pending": True,
                         "error": "Nexus non ha ancora risposto: il comando lo aspetta per 10 minuti."}
        if ok:
            return 200, {"success": True}
        return 400, {"success": False, "connected": True, "error": message or "Nexus non è riuscito a farlo."}

    # ---- What the rest of the server reads

    def memory_prompt(self) -> str | None:
        """The memories for the model's <memory> block, with the numbers its tools need."""
        doc = self.doc  # once: this runs in the chat's thread
        return doc and "\n".join(f"[{m.get('id')}] {' '.join(m['text'].split())}" for m in doc["memory"])

    def summary(self) -> dict:
        board = self.config.get("nexus_board") or {}
        return {
            "connected": self.connected(), "seen_at": self.seen_at, "fw": console_settings.board_state["version"],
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
            "night": part("night"), "settings": part("settings")}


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


def _alarm(data: dict) -> dict:
    return {
        **({"id": _number(data, "id", "Sveglia", 1, 9999)} if data.get("id") is not None else {}),
        "h": _number(data, "h", "Ora", 0, 23), "m": _number(data, "m", "Minuti", 0, 59),
        "days": _number(data, "days", "Giorni", 0, 127, 0), "on": _choice(data, "on", "Accesa", ON_OFF, True),
        "sound": _choice(data, "sound", "Suono", ("classic", "medium", "soft"), "classic"),
        "label": _text(data, "label", "Etichetta", LABEL_BYTES),
        "morning": _choice(data, "morning", "Domanda del mattino", ON_OFF, False),
    }


def _memory(data: dict) -> dict:
    return {
        **({"id": _number(data, "id", "Ricordo", 1, 9999)} if data.get("id") is not None else {}),
        "text": _text(data, "text", "Ricordo", MEMORY_BYTES, 1),
    }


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


def save_alarm(board: Board, data: dict):
    alarms = _doc_of(board)["alarms"]
    if data.get("id") is not None:  # a switch sends only what it changes
        _id(data, alarms, "Questa sveglia")
        data = {**next(a for a in alarms if a.get("id") == data["id"]), **data}
    elif len(alarms) >= MAX_ALARMS:
        raise ValueError(f"Ci sono già {MAX_ALARMS} sveglie: cancellane una.")
    return "alarms.save", _alarm(data)


def save_memory(board: Board, data: dict):
    memories = _doc_of(board)["memory"]
    if data.get("id") is not None:
        _id(data, memories, "Questo ricordo")
    elif len(memories) >= MAX_MEMORIES:
        raise ValueError(f"Ci sono già {MAX_MEMORIES} ricordi: cancellane uno.")
    return "memory.save", _memory(data)


def restore(board: Board, data: dict):
    doc = data.get("doc")
    if not isinstance(doc, dict):
        raise ValueError("Questo file non è una copia dei dati di Nexus.")
    doc = _readable(doc)
    if len(doc["alarms"]) > MAX_ALARMS or len(doc["memory"]) > MAX_MEMORIES:
        raise ValueError("La copia contiene troppe sveglie o troppi ricordi.")
    doc = {"alarms": [_alarm(a) for a in doc["alarms"]], "memory": [_memory(m) for m in doc["memory"]],
           "night": _night(doc["night"]), "settings": _settings(doc["settings"]) if doc["settings"] else {}}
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


# Path -> how its body becomes a command. The panel's page reads the result with a GET
COMMAND_ROUTES = {
    "/api/alarms": save_alarm,
    "/api/alarms/delete": lambda board, data: (
        "alarms.delete", {"id": _id(data, _doc_of(board)["alarms"], "Questa sveglia")}),
    "/api/alarms/stop": lambda board, data: ("alarm.stop", {}),
    "/api/memory": save_memory,
    "/api/memory/delete": lambda board, data: (
        "memory.delete", {"id": _id(data, _doc_of(board)["memory"], "Questo ricordo")}),
    "/api/memory/clear": lambda board, data: ("memory.clear", {}),
    "/api/night": lambda board, data: ("night.set", _night({**_doc_of(board)["night"], **data})),
    "/api/music": music,
    "/api/board/settings": lambda board, data: ("settings.set", _settings(data)),
    "/api/board/volume": lambda board, data: ("volume.set", {"volume": _number(data, "volume", "Volume", 0, 100)}),
    "/api/restore": restore,
}
