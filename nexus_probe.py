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
    m = llm["model_name"]
    for label, model, prompt, extra in [
        ("warm", m, short, {}), ("long", m, long_prompt, {}), ("short", m, short, {}),
        ("short-none", m, short, {"reasoning_effort": "none"}), ("short-minimal", m, short, {"reasoning_effort": "minimal"}),
        ("short-low", m, short, {"reasoning_effort": "low"}), ("long-minimal", m, long_prompt, {"reasoning_effort": "minimal"}),
        ("short", "gemini-3.1-flash-lite", short, {}), ("short", "gemini-2.5-flash-lite", short, {}),
        ("short", "gemini-flash-latest", short, {}), ("short-minimal", "gemini-flash-latest", short, {"reasoning_effort": "minimal"}),
        ("again", m, short, {})]:
        try:
            ask(label, model, prompt, extra)
        except Exception as e:
            log.info(f"PROBE {label} {model} {type(e).__name__} {str(e)[:160]}")
    import openai
    oc = openai.OpenAI(api_key=llm["api_key"], base_url=llm["base_url"])
    for i in range(3):
        t, c = time.monotonic(), time.thread_time()
        s = oc.chat.completions.create(model=m, stream=True, tools=tools, messages=[{"role": "system", "content": short}, {"role": "user", "content": "Come stai?"}])
        h = time.monotonic() - t; first = None
        for ch in s:
            first = first or time.monotonic() - t
        log.info(f"PROBE openai-client headers {h:.2f} first {first:.2f} end {time.monotonic()-t:.2f} cpu {time.thread_time()-c:.3f}")
    key = os.environ.get("GROQ_API_KEY")
    if key:
        gh = {"Authorization": f"Bearer {key}"}
        r = client.get("https://api.groq.com/openai/v1/models", headers=gh)
        log.info("PROBE groq models: " + " ".join(m["id"] for m in r.json().get("data", [])))
    log.info("PROBE done")

def start(config):
    threading.Thread(target=run, args=(config,), daemon=True).start()
