"""Voice games. The model plays them: the tool gives the rules and draws what must be secret or
random, because a model asked for "a number" always thinks of the same ones."""

import random

from plugins_func.register import register_function, ToolType, ActionResponse, Action

ONE_AT_A_TIME = "Una domanda alla volta, poi aspetta la risposta. "
TOPICS = ("geografia", "storia", "scienza", "cinema", "musica", "sport", "animali", "cucina", "arte", "spazio",
          "corpo umano", "invenzioni", "letteratura", "mitologia", "tecnologia")
SECRETS = ("il gatto", "la bicicletta", "la pizza", "la luna", "l'ombrello", "il pinguino", "la chitarra", "il treno",
           "il vulcano", "gli occhiali", "la torre di Pisa", "l'ape", "il gelato", "il castello", "la balena",
           "l'orologio", "il cactus", "la mongolfiera", "il pallone da calcio", "lo squalo", "il libro", "la neve",
           "il semaforo", "la lumaca", "il faro")
PLACES = ("un faro abbandonato", "un treno di notte", "una biblioteca senza fine", "un'isola che non è sulle mappe",
          "una stazione spaziale", "un castello sotto la neve", "un mercato di Venezia nel Settecento",
          "un bosco dove gli alberi parlano", "un museo dopo la chiusura", "un sottomarino")
LETTERS = "abcdefilmnoprstuv"

GAMES = {
    "quiz": lambda: (
        "Quiz di cinque domande con tre possibili risposte, dette a voce come «prima, seconda, terza». "
        f"Argomenti: {', '.join(random.sample(TOPICS, 5))}, se l'utente non ne vuole un altro. " + ONE_AT_A_TIME +
        "Dopo ogni risposta di' se è giusta, una curiosità in poche parole, il punteggio, e passa alla prossima. "
        "Solo domande con una risposta certa."),
    "indovinelli": lambda: (
        "Tre indovinelli in italiano, dal più facile. " + ONE_AT_A_TIME +
        "Se sbaglia dai un piccolo indizio; al terzo errore, o se si arrende, di' la soluzione e passa al prossimo."),
    "vero_o_falso": lambda: (
        f"Sette affermazioni sorprendenti, a turno vere e false in ordine casuale, su {', '.join(random.sample(TOPICS, 4))}. "
        + ONE_AT_A_TIME + "Dopo ogni risposta spiega in una frase e tieni il punteggio. Solo fatti sicuri."),
    "venti_domande": lambda: (
        f"Hai pensato a questa cosa segreta: {random.choice(SECRETS)}. Non dirla. L'utente fa fino a venti domande e tu "
        "rispondi solo «sì», «no» o «in parte», con il numero della domanda ogni tanto. Se indovina fagli festa; "
        "dopo la ventesima svela la risposta. Se invece vuole pensarla lui, scambiatevi i ruoli."),
    "storia_a_bivi": lambda: (
        f"Una storia a bivi ambientata in {random.choice(PLACES)}: l'utente è il protagonista. Racconta tre o quattro frasi, "
        "poi offri due strade in una domanda breve e aspetta. Le scelte hanno conseguenze; chiudi con un bel finale "
        "dopo sei o sette bivi."),
    "indovina_il_numero": lambda: (
        f"Il numero segreto, da 1 a 100, è {random.randint(1, 100)}. Non dirlo. A ogni tentativo rispondi solo «più alto» "
        "o «più basso», confrontando con cura i due numeri; quando indovina di' in quanti tentativi."),
    "catena_di_parole": lambda: (
        f"Catena di parole: comincia tu con una parola italiana che inizia per «{random.choice(LETTERS)}»; ognuno, a turno, "
        "ne dice una che comincia con le ultime due lettere della precedente. Niente ripetizioni né nomi propri. "
        "Rispondi solo con la tua parola, e con un'osservazione breve se la sua non vale."),
}

GIOCA_DESC = {
    "type": "function",
    "function": {
        "name": "gioca",
        "description": (
            "Comincia un gioco a voce e ne dà le regole: \"giochiamo\", \"fammi un quiz\", \"dimmi un indovinello\", "
            "\"raccontami una storia dove scelgo io\". Chiamala solo per cominciare, non a ogni turno."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tipo": {"type": "string", "enum": [*GAMES, "a_caso"], "description": "a_caso se l'utente non sceglie"},
            },
            "required": ["tipo"],
        },
    },
}


@register_function("gioca", GIOCA_DESC, ToolType.WAIT)
def gioca(tipo: str = "a_caso"):
    name = tipo if tipo in GAMES else random.choice(list(GAMES))
    return ActionResponse(
        Action.REQLLM,
        f"Gioco: {name.replace('_', ' ')}. {GAMES[name]()} Se l'utente vuole smettere, smetti subito con una frase "
        "gentile. Presenta il gioco in una frase e comincia adesso.", None)
