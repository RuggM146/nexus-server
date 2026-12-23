import asyncio
import base64
import time
import os
from config.logger import setup_logging
from typing import Optional, Tuple, List
from core.providers.asr.dto.dto import InterfaceType
from core.providers.asr.base import ASRProviderBase
from core import quota

import requests

TAG = __name__
logger = setup_logging()
SESSION = requests.Session()  # keeps the connection open between questions

class ASRProvider(ASRProviderBase):
    def __init__(self, config: dict, delete_audio_file: bool):
        self.interface_type = InterfaceType.NON_STREAM
        self.api_key = config.get("api_key")
        self.api_url = config.get("base_url")
        self.model = config.get("model_name")
        self.backup_models = config.get("backup_models") or []
        self.chat_backup = config.get("chat_backup") or {}
        self.language = config.get("language")
        self.output_dir = config.get("output_dir")
        self.delete_audio_file = delete_audio_file

        os.makedirs(self.output_dir, exist_ok=True)

    def requires_file(self) -> bool:
        return True

    async def speech_to_text(self, opus_data: List[bytes], session_id: str, artifacts=None) -> Tuple[Optional[str], Optional[str]]:
        file_path = None
        try:
            if artifacts is None:
                return "", None
            file_path = artifacts.file_path
                
            data = {"response_format": "verbose_json"}
            if self.language:  # es. "it": evita che Whisper scambi frasi brevi per un'altra lingua
                data["language"] = self.language
            with open(file_path, "rb") as audio_file:
                audio = audio_file.read()

            start_time = time.time()
            response = None
            for model in [self.model, *self.backup_models]:
                try:
                    # In a thread: the server's loop goes on sending and receiving audio meanwhile
                    response = await asyncio.to_thread(
                        SESSION.post, self.api_url, files={"file": ("audio.wav", audio)}, data={**data, "model": model},
                        headers={"Authorization": f"Bearer {self.api_key}"}, timeout=6,
                    )
                except requests.RequestException as e:
                    logger.bind(tag=TAG).warning(f"{model}: {e}")
                    break  # the other models are on the same server
                quota.note(model, response.status_code, response.headers, response.text if response.status_code == 429 else None)
                if response.status_code == 200:
                    break
                logger.bind(tag=TAG).warning(f"{model}: {response.status_code} - {response.text[:300]}")

            answered = response is not None and response.status_code == 200
            if not answered and self.chat_backup.get("api_key"):
                text = await asyncio.to_thread(self._ask_chat_model, audio)
                logger.bind(tag=TAG).info(f"Heard by {self.chat_backup['model_name']} in {time.time() - start_time:.2f} s: {len(text)} characters")
                return text, file_path
            if answered:
                result = response.json()
                text = result.get("text", "")
                scores = [(round(s.get("no_speech_prob", 0), 3), round(s.get("avg_logprob", 0), 2))
                          for s in result.get("segments") or []]
                logger.bind(tag=TAG).info(f"Heard in {time.time() - start_time:.2f} s: {len(text)} characters {scores}")
                return text, file_path
            else:
                raise Exception("API请求失败: no model answered")
                
        except Exception as e:
            logger.bind(tag=TAG).error(f"语音识别失败: {e}")
            return None, None  # None = failed, "" = no words heard

    def _ask_chat_model(self, audio: bytes) -> str:
        """A chat model that also listens, for when the transcription models are out of quota."""
        response = SESSION.post(
            self.chat_backup["url"], timeout=15,
            headers={"Authorization": f"Bearer {self.chat_backup['api_key']}"},
            json={"model": self.chat_backup["model_name"], "temperature": 0, "messages": [{"role": "user", "content": [
                {"type": "text", "text": self.chat_backup["prompt"]},
                {"type": "input_audio", "input_audio": {"data": base64.b64encode(audio).decode(), "format": "wav"}},
            ]}]},
        )
        quota.note(self.chat_backup["model_name"], response.status_code, response.headers,
                   response.text if response.status_code == 429 else None)
        response.raise_for_status()
        return (response.json()["choices"][0]["message"].get("content") or "").strip()
