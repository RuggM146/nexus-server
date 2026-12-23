import json
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from functools import partial

from config.logger import setup_logging
from core.http_client import CLIENT
from core.providers.llm.base import LLMProviderBase

TAG = __name__
logger = setup_logging()

BACKUP_AFTER = 1.6  # seconds the main model has to start answering: the backup is worse with the tools
CALLS = ThreadPoolExecutor(8, thread_name_prefix="llm")


class Stream:
    """The answer of a model, piece by piece (server-sent events)."""

    def __init__(self, response):
        self.response = response

    def __iter__(self):
        # To the very end, also after [DONE]: a connection closed before cannot be used again
        for line in self.response.iter_lines():
            if line.startswith("data:") and line[5:].strip() != "[DONE]":
                piece = json.loads(line[5:])
                if piece.get("error"):
                    raise RuntimeError(f"The answer stopped: {piece['error']}")
                yield piece

    def close(self):
        self.response.close()


def ask(base_url, api_key, timeout, **params):
    """Asks a service that speaks like OpenAI; its own package took 1.5 s of CPU and 30 MB to load."""
    response = CLIENT.send(CLIENT.build_request(
        "POST", f"{base_url.rstrip('/')}/chat/completions", json=params, timeout=timeout,
        headers={"Authorization": f"Bearer {api_key}"}), stream=True)
    if response.status_code != 200:
        try:
            raise RuntimeError(f"{response.status_code} {response.read().decode(errors='replace')[:500]}")
        finally:
            response.close()
    return Stream(response)


def _plain_tool_calls(messages):
    """Without Gemini's signatures, which the other providers refuse."""
    return [
        {**m, "tool_calls": [{k: call[k] for k in ("id", "type", "function")} for call in m["tool_calls"]]}
        if m.get("tool_calls") else m
        for m in messages
    ]


def _signed_tool_calls(messages):
    """Gemini refuses the tool calls the backup made, unsigned: this is the placeholder Google documents."""
    signature = {"google": {"thought_signature": "skip_thought_signature_validator"}}
    return [
        {**m, "tool_calls": [{**call, "extra_content": signature} for call in m["tool_calls"]]}
        if m.get("tool_calls") and not any(call.get("extra_content") for call in m["tool_calls"]) else m
        for m in messages
    ]


class LLMProvider(LLMProviderBase):
    def __init__(self, config):
        self.model_name, self.base_url = config["model_name"], config["base_url"]
        self.options = {key: config[key] for key in ("max_tokens", "temperature") if config.get(key) is not None}
        timeout = config.get("timeout", 300)
        self.client = partial(ask, self.base_url, config.get("api_key"), timeout)
        self.backup = config.get("backup") or {}
        if self.backup.get("api_key"):
            self.backup_client = partial(ask, self.backup["base_url"], self.backup["api_key"], timeout)

    def _create(self, request_params):
        """The stream of the model that starts first: the backup is asked only if the main one is slow or fails."""
        params = request_params
        if "googleapis.com" in self.base_url:
            params = {**params, "messages": _signed_tool_calls(params["messages"])}
        calls = [CALLS.submit(self.client, **params)]
        if self.backup.get("api_key"):
            wait(calls, BACKUP_AFTER)
            if not calls[0].done() or calls[0].exception():
                params = {**request_params, **self.backup.get("params", {}), "model": self.backup["model_name"],
                          "messages": _plain_tool_calls(request_params["messages"])}
                calls.append(CALLS.submit(self.backup_client, **params))
        for call in as_completed(calls):
            if call.exception():
                logger.bind(tag=TAG).warning(f"Model request failed: {call.exception()}")
                continue
            if call is not calls[0]:
                logger.bind(tag=TAG).info(f"Answer from the backup model {self.backup['model_name']}")
            for other in calls:
                if other is not call:
                    other.add_done_callback(lambda late: late.exception() or late.result().close())
            return call.result()
        raise calls[0].exception()

    def response(self, session_id, dialogue):
        for content, _ in self.response_with_functions(session_id, dialogue):
            if content:
                yield content

    def response_with_functions(self, session_id, dialogue, functions=None):
        request = {"model": self.model_name, "messages": [{"content": "", **m} for m in dialogue], "stream": True,
                   "stream_options": {"include_usage": True}, **self.options}
        if functions:
            request["tools"] = functions
        stream = self._create(request)
        try:
            for piece in stream:
                if piece.get("choices"):
                    delta = piece["choices"][0].get("delta") or {}
                    yield delta.get("content"), delta.get("tool_calls")
                elif usage := piece.get("usage"):
                    logger.bind(tag=TAG).info(f"Tokens: {usage.get('prompt_tokens')} asked, "
                                              f"{usage.get('completion_tokens')} answered")
        finally:
            stream.close()
