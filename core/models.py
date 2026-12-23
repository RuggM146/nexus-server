"""Which models still exist. A service switches each of them off sooner or later: then the next of its
list answers, and the maker is told (core/watch.py)."""
import re
import time

AGAIN_S = 6 * 3600  # then it is asked again: in July 2026 Google refused a living model by mistake
_gone = {}  # model -> when it was refused
_locked = set()  # services that refuse our key


class Refused(RuntimeError):
    """An answer other than 200, with its status."""

    def __init__(self, status, text):
        super().__init__(f"{status} {text}")
        self.status = status


def _service(model) -> str:
    return "Google" if model.startswith("gemini") else "Groq"


def gone(model, status, text) -> bool:
    """Whether the answer means that the model is not there any more, or not for free: a passing fault is not that."""
    if status == 404 or status == 400 and "decommissioned" in text or status == 429 and re.search(r"limit:? 0\b", text, re.I):
        _gone[model] = time.time()
        return True
    if status in (401, 403) or status == 400 and "api key" in text.lower():
        _locked.add(_service(model))
    return False


def answered(model):
    _gone.pop(model, None)
    _locked.discard(_service(model))


def order(names) -> list:
    """The models to ask, in their order; the ones that are gone at the end, for when nothing else is left."""
    return sorted(dict.fromkeys(names), key=lambda name: time.time() - _gone.get(name, 0) < AGAIN_S)


def missing() -> list:
    return list(_gone)


def locked() -> list:
    return list(_locked)
