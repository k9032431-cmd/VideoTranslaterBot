"""Google Gemini as the translator for local mode: whole-conversation context and line lengths that
fit the speaker's time, through Gemini's OpenAI-compatible endpoint.

Gemini model names change often, so unless GEMINI_MODEL is set the newest "flash" model is picked
from the live model list. The free tier has daily limits: whatever Gemini can't translate falls
back to the local NLLB model (see job.py).
"""

import logging
import re

from openai import AsyncOpenAI

log = logging.getLogger(__name__)

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
FALLBACK_MODEL = "gemini-flash-latest"
_FLASH_RE = re.compile(r"^gemini-(\d+(?:\.\d+)?)-flash$")


def make_client(api_key: str, base_url: str = BASE_URL) -> AsyncOpenAI:
    # Free-tier per-minute limits answer 429 often; the client waits for the advertised delay.
    return AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=8, timeout=300)


def newest_flash(model_ids: list[str]) -> str | None:
    """'gemini-3.7-flash' over 'gemini-2.5-flash'; previews, lite, image and tts variants are skipped."""
    versions = []
    for model_id in model_ids:
        name = model_id.removeprefix("models/")
        if match := _FLASH_RE.match(name):
            versions.append((tuple(int(x) for x in match.group(1).split(".")), name))
    return max(versions)[1] if versions else None


class GeminiTranslator:
    def __init__(self, api_key: str, model: str = "", base_url: str = BASE_URL) -> None:
        self.client = make_client(api_key, base_url)
        self._configured = model
        self._model: str | None = model or None

    async def model(self) -> str:
        if self._model is None:
            try:
                models = await self.client.models.list()
                self._model = newest_flash([m.id async for m in models]) or FALLBACK_MODEL
            except Exception:
                log.warning("Could not list Gemini models, using %s", FALLBACK_MODEL, exc_info=True)
                self._model = FALLBACK_MODEL
            log.info("Gemini model: %s", self._model)
        return self._model

    async def close(self) -> None:
        await self.client.close()
