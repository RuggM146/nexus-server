"""PreToolUse hook: blocca Edit/Write che scrivono una chiave API (sk-, gsk_, AIza...) in un file."""
import json
import re
import sys

tool_input = json.load(sys.stdin).get("tool_input", {})
text = tool_input.get("content", "") + tool_input.get("new_string", "")
if re.search(r"sk-[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}", text):
    print("Bloccato: chiave API nel file. Usa una variabile d'ambiente (es. GEMINI_API_KEY).", file=sys.stderr)
    sys.exit(2)  # 2 = blocca lo strumento e mostra il messaggio a Claude
