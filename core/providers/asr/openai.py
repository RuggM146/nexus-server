import asyncio
import base64
import time
from config.logger import setup_logging
from typing import Optional
from core.providers.asr.base import ASRProviderBase
from core import models, quota
from core.http_client import CLIENT

import httpx

TAG = __name__
logger = setup_logging()

class ASRProvider(ASRProviderBase):
    def __init__(self, config: dict):
        self.api_key = config.get("api_key")
        self.api_url = config.get("base_url")
        self.model = config.get("model_name")
        self.backup_models = config.get("backup_models") or []
        self.chat_backup = config.get("chat_backup") or {}
        self.language = config.get("language")

    async def speech_to_text(self, wav: bytes) -> Optional[str]:
        try:
            data = {"response_format": "verbose_json"}
            if self.language:  # es. "it": evita che Whisper scambi frasi brevi per un'altra lingua
                data["language"] = self.language
            start_time = time.time()
            response = None
            for model in models.order([self.model, *self.backup_models]):
                try:
                    # In a thread: the server's loop goes on sending and receiving audio meanwhile
                    response = await asyncio.to_thread(
                        CLIENT.post, self.api_url, files={"file": ("audio.wav", wav)}, data={**data, "model": model},
                        headers={"Authorization": f"Bearer {self.api_key}"}, timeout=6,
                    )
                except httpx.HTTPError as e:
                    logger.bind(tag=TAG).warning(f"{model}: {e}")
                    break  # the other models are on the same server
                quota.note(model, response.status_code, response.headers, response.text if response.status_code == 429 else None)
                if response.status_code == 200:
                    models.answered(model)
                    break
                models.gone(model, response.status_code, response.text)
                logger.bind(tag=TAG).warning(f"{model}: {response.status_code} - {response.text[:300]}")

            answered = response is not None and response.status_code == 200
            if not answered and self.chat_backup.get("api_key"):
                text = await asyncio.to_thread(self._ask_chat_model, wav)
                logger.bind(tag=TAG).info(f"Heard by {self.chat_backup['model_name']} in {time.time() - start_time:.2f} s: {len(text)} characters")
                return text
            if answered:
                result = response.json()
                text = result.get("text", "")
                scores = [(round(s.get("no_speech_prob", 0), 3), round(s.get("avg_logprob", 0), 2))
                          for s in result.get("segments") or []]
                logger.bind(tag=TAG).info(f"Heard in {time.time() - start_time:.2f} s: {len(text)} characters {scores}")
                return text
            else:
                raise Exception("API请求失败: no model answered")
                
        except Exception as e:
            logger.bind(tag=TAG).error(f"语音识别失败: {e}")
            return None

    def _ask_chat_model(self, wav: bytes) -> str:
        """A chat model that also listens, for when the transcription models are out of quota."""
        for model in models.order([self.chat_backup["model_name"], *self.chat_backup.get("next_models", ())]):
            response = CLIENT.post(
                self.chat_backup["url"], timeout=15,
                headers={"Authorization": f"Bearer {self.chat_backup['api_key']}"},
                json={"model": model, **({"temperature": 0} if model == self.chat_backup["model_name"] else {}),
                      "messages": [{"role": "user", "content": [
                    {"type": "text", "text": self.chat_backup["prompt"]},
                    {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
                ]}]},
            )
            if not models.gone(model, response.status_code, response.text):
                break
        response.raise_for_status()
        models.answered(model)
        return (response.json()["choices"][0]["message"].get("content") or "").strip()
