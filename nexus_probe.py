"""Temporary: measures on Render where the answer time goes. Removed in the next commit."""
import json, threading, time, os, hashlib
import httpx
from config.logger import setup_logging

log = setup_logging().bind(tag="PROBE")

def run(config):
    try:
        _run(config)
    except Exception as e:
        log.info(f"PROBE failed {type(e).__name__} {str(e)[:200]}")

def _run(config):
    time.sleep(12)
    t, c = time.monotonic(), time.thread_time()
    while time.thread_time() - c < 0.2:
        hashlib.sha256(b"x" * 100000).digest()
    log.info(f"PROBE cpu: 0.2 s of work took {time.monotonic() - t:.2f} s")
    llm = config["LLM"]["GeminiLLM"]
    head = {"Authorization": f"Bearer {llm['api_key']}"}
    base = llm["base_url"].rstrip("/")
    client = httpx.Client(timeout=30, http2=False)
    r = client.get(base + "/models", headers=head)
    names = [m["id"].split("/")[-1] for m in r.json().get("data", [])]
    log.info("PROBE models: " + " ".join(n for n in names if "flash" in n and not any(w in n for w in ("image", "tts", "audio", "live", "embedding"))))
    from plugins_func.register import all_function_registry
    tools = [f.description for f in all_function_registry.values()][:16]
    with open("agent-base-prompt.txt", encoding="utf-8") as f:
        long_prompt = f.read()
    short = "Sei Nexus, un assistente vocale da tavolo. Rispondi in italiano in una o due frasi."
    def ask(label, model, prompt, extra, question="Qual è la capitale del Portogallo?", with_tools=True):
        body = {"model": model, "stream": True, "stream_options": {"include_usage": True}, "max_tokens": 300, "temperature": 0.7,
                "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": question}], **extra}
        if with_tools:
            body["tools"] = tools
        t, c = time.monotonic(), time.thread_time()
        first = head_t = None; text = ""; usage = None; chunks = 0
        with client.stream("POST", base + "/chat/completions", json=body, headers=head) as r:
            head_t = time.monotonic() - t
            if r.status_code != 200:
                log.info(f"PROBE {label} {model} HTTP {r.status_code} {r.read().decode()[:160]!r}")
                return
            for line in r.iter_lines():
                if line.startswith("data: {"):
                    d = json.loads(line[6:]); chunks += 1
                    delta = (d.get("choices") or [{}])[0].get("delta", {})
                    if first is None and (delta.get("content") or delta.get("tool_calls")):
                        first = time.monotonic() - t
                    text += delta.get("content") or json.dumps(delta.get("tool_calls") or "")[:60].strip('"')
                    usage = d.get("usage") or usage
        u = {k: v for k, v in (usage or {}).items() if isinstance(v, int)}
        log.info(f"PROBE {label} {model} headers {head_t:.2f} first {first or -1:.2f} end {time.monotonic()-t:.2f} cpu {time.thread_time()-c:.3f} chunks {chunks} {u} {text[:60]!r}")
    key = os.environ.get("GROQ_API_KEY")
    from concurrent.futures import ThreadPoolExecutor
    def timed(model, question="Qual è la capitale del Portogallo?", groq=False, extra=None):
        url, h = ("https://api.groq.com/openai/v1", {"Authorization": f"Bearer {key}"}) if groq else (base, head)
        body = {"model": model, "stream": True, "max_tokens": 400, "temperature": 0.7, "tools": tools,
                "messages": [{"role": "system", "content": short}, {"role": "user", "content": question}], **(extra or {})}
        t = time.monotonic(); text = ""; first = None
        try:
            with client.stream("POST", url + "/chat/completions", json=body, headers=h) as r:
                if r.status_code != 200:
                    return f"HTTP{r.status_code} {r.read().decode()[:90]!r}", ""
                for line in r.iter_lines():
                    if line.startswith("data: {"):
                        delta = (json.loads(line[6:]).get("choices") or [{}])[0].get("delta", {})
                        if delta.get("content") or delta.get("tool_calls"):
                            first = first or time.monotonic() - t
                        text += delta.get("content") or "".join((c.get("function") or {}).get("name", "") + str((c.get("function") or {}).get("arguments", "")) for c in delta.get("tool_calls") or [])
        except Exception as e:
            return type(e).__name__, ""
        return f"{first or -1:.2f}", text
    pool = ThreadPoolExecutor(4)
    models = ["gemini-flash-lite-latest", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    seen = {m: [] for m in models + ["pair", "groq120", "groq20", "qwen"]}
    for round in range(5):
        for m in models:
            seen[m].append(timed(m)[0])
        a, b = pool.submit(timed, models[0]), pool.submit(timed, models[0])
        seen["pair"].append(a.result()[0] + "/" + b.result()[0])
        if round < 3:
            seen["groq120"].append(timed("openai/gpt-oss-120b", groq=True, extra={"reasoning_effort": "low"})[0])
            seen["groq20"].append(timed("openai/gpt-oss-20b", groq=True, extra={"reasoning_effort": "low"})[0])
            seen["qwen"].append(timed("qwen/qwen3.8-27b", groq=True)[0])
        time.sleep(12)
    for m, v in seen.items():
        log.info(f"PROBE2 {m}: " + " ".join(v))
    for q in ("Che tempo fa domani a Roma?", "Raccontami in breve chi era Platone.", "Mettimi un po' di jazz alla radio"):
        for m, g, e in ((models[0], False, None), (models[2], False, None), ("openai/gpt-oss-120b", True, {"reasoning_effort": "low"}), ("qwen/qwen3.8-27b", True, None)):
            r = timed(q and m, q, g, e)
            log.info(f"PROBE3 {m} {q[:12]} {r[0]} {r[1][:260]!r}")
        time.sleep(15)
    log.info("PROBE done")

def start(config):
    threading.Thread(target=run, args=(config,), daemon=True).start()
