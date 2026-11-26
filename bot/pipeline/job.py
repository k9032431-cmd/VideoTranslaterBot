"""Runs the full translation of one video: audio → text → translation → subtitles / voice-over → video."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from openai import AsyncOpenAI

from .. import languages
from ..config import Config
from ..languages import Language
from . import dubbing, local, media, render, speakers, subtitles, transcribe, translate, voices
from .gemini import GeminiTranslator

log = logging.getLogger(__name__)

# stage key (an i18n key) and progress 0..1 (or None when unknown)
Reporter = Callable[[str, float | None], Awaitable[None]]


class NoSpeechError(Exception):
    pass


class SameLanguageError(Exception):
    pass


@dataclass
class JobParams:
    video: Path
    work_dir: Path
    source: str  # language code or "auto"
    target: str
    mode: str  # subtitles | voice | both | multi | multi_both
    max_height: int | None = None  # output quality (short side), None = as the original


@dataclass
class JobResult:
    source: Language
    srt: Path
    video: Path | None
    audio: Path | None  # voice-over track, provided when the video is too large to send
    translator: str = ""  # who translated: "gemini", "nllb", "gemini+nllb" (Gemini ran out midway), or the LLM


def _language(code: str | None) -> Language:
    lang = languages.from_whisper(code)
    if lang:
        return lang
    name = (code or "the original language").strip()
    return Language(code=name, flag="🏳️", native=name.capitalize(), english=name.capitalize())


async def _translate_local(
    gemini: GeminiTranslator | None, config: Config, segments, source: Language, target: Language,
    for_voice: bool, report: Reporter,
) -> str:
    """Gemini when a key is configured (context-aware, fits line lengths), NLLB for anything left."""
    used = "nllb"
    if gemini and source.english:
        try:
            await translate.translate(
                gemini.client, await gemini.model(), segments, source, target, for_voice=for_voice,
                reasoning_effort="low", on_progress=lambda p: report("stage_translate", p),
            )
            return "gemini"
        except Exception:
            # Daily limit reached, Gemini unreachable or confused: the rest is done locally.
            done = sum(1 for s in segments if s.translation)
            log.warning("Gemini translated %d of %d lines; NLLB does the rest", done, len(segments), exc_info=True)
            used = "gemini+nllb" if done else "nllb"
    rest = [s for s in segments if not s.translation]
    if rest:
        await local.translate(
            rest, source, target, config.translate_model, config.models_dir,
            on_progress=lambda p: report("stage_translate", p),
        )
    return used


async def run_job(
    client: AsyncOpenAI | None, config: Config, params: JobParams, report: Reporter,
    gemini: GeminiTranslator | None = None,
) -> JobResult:
    work = params.work_dir
    target = languages.get(params.target)
    voice = params.mode in ("voice", "both", "multi", "multi_both")
    multi = params.mode in ("multi", "multi_both")
    burn_subs = params.mode in ("subtitles", "both", "multi_both")

    await report("stage_audio", None)
    if not await media.has_audio(params.video):
        raise NoSpeechError
    total = await media.duration(params.video)
    speech = work / "speech.mp3"
    await media.extract_speech_audio(params.video, speech)

    await report("stage_transcribe", 0.0)
    language = None if params.source == "auto" else params.source
    if config.provider == "local":
        segments, detected = await local.transcribe(
            speech, language, config.transcribe_model, config.models_dir,
            on_progress=lambda p: report("stage_transcribe", p),
        )
    else:
        segments, detected = await transcribe.transcribe(
            client, config.transcribe_model, speech, work, language,
            on_progress=lambda p: report("stage_transcribe", p),
        )
    if not segments:
        raise NoSpeechError

    found_speakers: dict[int, speakers.Speaker] = {}
    if multi:
        await report("stage_speakers", 0.0)
        found_speakers = await speakers.assign(
            speech, segments, config.models_dir, on_progress=lambda p: report("stage_speakers", p),
        )
    speech.unlink(missing_ok=True)
    if config.provider == "local":
        # NLLB translates each piece without context: give it whole sentences (one speaker each).
        segments = local.merge_sentences(segments)
    source = _language(detected) if params.source == "auto" else languages.get(params.source)
    if source.code == target.code:
        raise SameLanguageError
    log.info("Transcribed %d segments (%s)", len(segments), source.code)

    await report("stage_translate", 0.0)
    if config.provider == "local":
        translator = await _translate_local(gemini, config, segments, source, target, voice, report)
    else:
        translator = config.translate_model
        await translate.translate(
            client, config.translate_model, segments, source, target, for_voice=voice,
            reasoning_effort=config.translate_reasoning_effort,
            on_progress=lambda p: report("stage_translate", p),
        )

    srt = work / f"subtitles_{target.code}.srt"
    srt.write_text(subtitles.to_srt(subtitles.build_cues(segments, target.code)), encoding="utf-8")

    dub_track: Path | None = None
    if voice:
        await report("stage_tts", 0.0)
        if multi:
            segment_voices = await voices.per_segment(
                config.tts_engine, target, segments, found_speakers, config.tts_voice,
            )
        else:
            one = await voices.single_voice(config.tts_engine, target, config.tts_gender, config.tts_voice)
            segment_voices = [one] * len(segments)
        dub_track = await dubbing.synthesize(
            client, config.tts_engine, config.tts_model, segment_voices,
            segments, target, work, total,
            on_progress=lambda p: report("stage_tts", p),
        )

    output: Path | None = None
    if await media.has_video(params.video):
        await report("stage_render", 0.0)
        output = work / f"translated_{target.code}.mp4"
        await render.render(
            params.video, output, work, total,
            on_progress=lambda p: report("stage_render", p),
            srt=srt if burn_subs else None,
            dub=dub_track,
            original_volume=config.original_volume,
            max_height=params.max_height,
        )

    audio: Path | None = None
    if dub_track and (output is None or output.stat().st_size > config.max_upload_bytes):
        audio = work / f"voiceover_{target.code}.m4a"
        await render.export_audio(dub_track, audio)

    return JobResult(source=source, srt=srt, video=output, audio=audio, translator=translator)
