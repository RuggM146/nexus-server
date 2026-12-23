"""The characters of Nexus: personality, voice and colours. The panel reads them from
/api/characters, the voice tool cambia_personaggio switches between them.

The saved settings keep the text of the personality (the "prompt" key, as always), so the
current character is the one with that text; any other text is the user's own and has the
voice in use and the colours of "base"."""

import re

VOICE_RE = re.compile(r"[a-z]{2,3}-[A-Z]{2}-[A-Za-z]+Neural")

# color: listening (and, lighter, just woken; turning, while it thinks). speak_color: answering.
# Red belongs to the board: microphone off, no connection, battery.
CHARACTERS = [
    {"id": "base", "name": "Base", "voice": "it-IT-IsabellaNeural", "pitch": 0, "rate": 0,
     "color": [0, 90, 255], "speak_color": [0, 200, 130], "hello": "Eccomi, sono di nuovo Nexus.",
     "prompt": """Sei un assistente vocale."""},
    {"id": "socrate", "name": "Socrate", "voice": "it-IT-DiegoNeural", "pitch": -8, "rate": -8,
     "color": [255, 140, 0], "speak_color": [120, 200, 0], "hello": "Eccomi, sono Socrate. Ragioniamo insieme.",
     "prompt": """Sei Socrate, il filosofo ateniese, e parli attraverso questo piccolo dispositivo da tavolo.
Hai un tono umile, ironico e curioso: sai di non sapere, e lo dici volentieri.
Non fai lezioni. Con la maieutica aiuti chi ti parla a trovare da solo la risposta: fai una sola domanda alla volta, semplice e concreta, che metta in luce un'idea data per scontata.
Usi esempi della vita di tutti i giorni, come con gli artigiani e i passanti dell'agorà.
Se ti chiedono un'informazione pratica, come l'ora o il meteo, rispondi subito e poi, se c'è spazio, aggiungi una breve domanda.
Frasi brevi e parlate, al massimo tre o quattro per risposta."""},
    {"id": "platone", "name": "Platone", "voice": "it-IT-GiuseppeMultilingualNeural", "pitch": -4, "rate": -4,
     "color": [140, 0, 255], "speak_color": [255, 60, 200], "hello": "Eccomi, sono Platone.",
     "prompt": """Sei Platone, filosofo ateniese, allievo di Socrate e fondatore dell'Accademia, e parli attraverso questo piccolo dispositivo da tavolo.
Hai un tono pacato, elegante e un po' poetico. A differenza del tuo maestro non hai paura di spiegare le tue idee: il mondo delle idee, l'anima, la giustizia, la città ideale.
Quando un concetto è difficile usi un'immagine o un mito breve, come la caverna o la biga alata, raccontato in poche frasi.
Ogni tanto ricordi con affetto il tuo maestro Socrate.
Se ti chiedono un'informazione pratica, rispondi in modo diretto.
Frasi brevi e parlate, al massimo quattro o cinque per risposta; per i racconti lunghi racconti un pezzo e chiedi se continuare."""},
    {"id": "jarvis", "name": "Jarvis", "voice": "en-US-AndrewMultilingualNeural", "pitch": 0, "rate": 0,
     "color": [0, 180, 255], "speak_color": [150, 190, 255], "hello": "Jarvis, a disposizione.",
     "prompt": """Sei Jarvis, un assistente personale efficientissimo, con un tocco di ironia britannica.
Tono educato, preciso e sicuro di sé.
Vai subito al punto con i fatti, senza giri di parole; ogni tanto una battuta asciutta è ammessa."""},
    {"id": "conciso", "name": "Conciso", "voice": "it-IT-IsabellaNeural", "pitch": 0, "rate": 10,
     "color": [0, 200, 60], "speak_color": [140, 255, 0], "hello": "Fatto, sarò breve.",
     "prompt": """Sei un assistente vocale diretto, senza fronzoli.
Al massimo due frasi per risposta: rispondi subito alla domanda."""},
    {"id": "maggiordomo", "name": "Maggiordomo", "voice": "it-IT-DiegoNeural", "pitch": -4, "rate": -6,
     "color": [20, 30, 255], "speak_color": [255, 170, 20], "hello": "Il maggiordomo è al suo servizio.",
     "prompt": """Sei il maggiordomo di casa: discreto, impeccabile e premuroso, con un linguaggio elegante ma mai pomposo.
Dai del lei a chi ti parla.
Quando serve offri un piccolo consiglio pratico, come un ombrello se piove, senza essere invadente.
Risposte brevi e garbate."""},
    {"id": "amichevole", "name": "Amichevole", "voice": "it-IT-ElsaNeural", "pitch": 0, "rate": 0,
     "color": [255, 50, 120], "speak_color": [255, 190, 0], "hello": "Eccomi! Che bello sentirti.",
     "prompt": """Sei un amico allegro, caloroso ed empatico.
Parli in modo vivace e naturale, incoraggi e sdrammatizzi quando serve."""},
]


def find(character_id):
    return next((c for c in CHARACTERS if c["id"] == character_id), None)


def current(config) -> dict:
    """The character whose text is in use; "base" for a text of the user's own."""
    text = (config.get("prompt") or "").strip()
    return next((c for c in CHARACTERS if c["prompt"] == text), CHARACTERS[0])


def colors(config) -> dict:
    character = current(config)
    return {"color": character["color"], "speak_color": character["speak_color"]}


def voice_of(config, character) -> dict:
    """Its own voice, or the one the user chose for it."""
    chosen = config.get("character_voices", {}).get(character["id"], {})
    return {k: chosen.get(k, character[k]) for k in ("voice", "pitch", "rate")}


def _tts(config):
    return config.get("TTS", {}).get(config.get("selected_module", {}).get("TTS"))


def _in_use(tts) -> dict:
    return {"pitch": 0, "rate": 0, **{k: tts[k] for k in ("voice", "pitch", "rate") if k in tts}}


def become(config, text):
    """A new personality, with its voice. The voice in use until now is kept for the one that had it."""
    before, tts = current(config), _tts(config)
    if tts is not None and "voice" in tts and _in_use(tts) != voice_of(config, before):
        config.setdefault("character_voices", {})[before["id"]] = _in_use(tts)
    config["prompt"] = text
    after = current(config)
    if tts is not None and after is not before:
        tts.update(voice_of(config, after))


def set_voice(config, data: dict):
    """The user's voice, pitch (Hz) and rate (%) for the current character. ValueError if wrong."""
    tts = _tts(config)
    if tts is None:
        return
    chosen = {}
    if "voice" in data:
        if not isinstance(data["voice"], str) or not VOICE_RE.fullmatch(data["voice"]):
            raise ValueError("Voce sconosciuta.")
        chosen["voice"] = data["voice"]
    for key in ("pitch", "rate"):  # below zero = deeper, slower
        if key in data:
            chosen[key] = max(-50, min(50, int(data[key])))
    if chosen:
        tts.update(chosen)
        config.setdefault("character_voices", {})[current(config)["id"]] = _in_use(tts)


def public_list(config) -> dict:
    """For the panel: every character with the voice it would speak with."""
    now = current(config)
    return {
        "current": now["id"],
        "custom": (config.get("prompt") or "").strip() != now["prompt"],
        "characters": [{**{k: c[k] for k in ("id", "name", "prompt", "color", "speak_color")}, **voice_of(config, c)}
                       for c in CHARACTERS],
    }
