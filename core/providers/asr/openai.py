import asyncio
import time
import os
from config.logger import setup_logging
from typing import Optional, Tuple, List
from core.providers.asr.dto.dto import InterfaceType
from core.providers.asr.base import ASRProviderBase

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
                
            data = {"model": self.model, "response_format": "verbose_json"}
            if self.language:  # es. "it": evita che Whisper scambi frasi brevi per un'altra lingua
                data["language"] = self.language
            with open(file_path, "rb") as audio_file:
                audio = audio_file.read()

            start_time = time.time()
            # In a thread: the server's loop goes on sending and receiving audio meanwhile
            response = await asyncio.to_thread(
                SESSION.post, self.api_url, files={"file": ("audio.wav", audio)}, data=data,
                headers={"Authorization": f"Bearer {self.api_key}"}, timeout=10,
            )

            if response.status_code == 200:
                result = response.json()
                text = result.get("text", "")
                scores = [(round(s.get("no_speech_prob", 0), 3), round(s.get("avg_logprob", 0), 2))
                          for s in result.get("segments") or []]
                logger.bind(tag=TAG).info(f"Heard in {time.time() - start_time:.2f} s: {text} {scores}")
                return text, file_path
            else:
                raise Exception(f"API请求失败: {response.status_code} - {response.text}")
                
        except Exception as e:
            logger.bind(tag=TAG).error(f"语音识别失败: {e}")
            return "", None
        
