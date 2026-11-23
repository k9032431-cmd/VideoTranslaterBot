"""Local mode: speech recognition (faster-whisper) and translation (NLLB-200) run on the server itself.

No accounts, keys or daily limits — only CPU time. Models are downloaded once into DATA_DIR/models
and stay loaded in memory between jobs.
"""

import asyncio
import logging
import os
import re
import subprocess
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..languages import Language
from .models import Segment
from .transcribe import _keep, _merge_duplicates, has_words

log = logging.getLogger(__name__)

TRANSLATE_BATCH = 16
_lock = threading.Lock()
_whisper_cache: dict[str, object] = {}
_nllb_cache: dict[str, tuple[object, object]] = {}


class UnsupportedLanguageError(Exception):
    pass


def _threads() -> int:
    return max(os.cpu_count() or 1, 1)


def _decode_audio(path: Path):
    """16 kHz mono float32 samples via ffmpeg (faster-whisper's own decoder breaks on newer PyAV)."""
    import numpy as np

    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.float32)


def load_whisper(name: str, models_dir: Path):
    from faster_whisper import WhisperModel

    with _lock:
        if name not in _whisper_cache:
            log.info("Loading Whisper model %s", name)
            _whisper_cache[name] = WhisperModel(
                name, device="cpu", compute_type="int8", cpu_threads=_threads(),
                download_root=str(models_dir / "whisper"),
            )
        return _whisper_cache[name]


def load_nllb(repo: str, models_dir: Path):
    import ctranslate2
    import tokenizers
    from huggingface_hub import snapshot_download

    with _lock:
        if repo not in _nllb_cache:
            log.info("Loading translation model %s", repo)
            path = snapshot_download(
                repo, cache_dir=str(models_dir / "nllb"),
                allow_patterns=["model.bin", "config.json", "shared_vocabulary.*", "tokenizer.json"],
            )
            translator = ctranslate2.Translator(path, device="cpu", compute_type="int8", intra_threads=_threads())
            tokenizer = tokenizers.Tokenizer.from_file(os.path.join(path, "tokenizer.json"))
            _nllb_cache[repo] = (translator, tokenizer)
        return _nllb_cache[repo]


async def _run_in_thread(
    work: Callable[[threading.Event, Callable[[float], None]], object],
    on_progress: Callable[[float], Awaitable[None]],
):
    """Run blocking `work` in a thread, forwarding progress; stop it if the job is cancelled."""
    loop = asyncio.get_running_loop()
    stop = threading.Event()

    def report(value: float) -> None:
        asyncio.run_coroutine_threadsafe(on_progress(value), loop)

    try:
        return await asyncio.to_thread(work, stop, report)
    except asyncio.CancelledError:
        stop.set()
        raise


class _Stopped(Exception):
    pass


async def transcribe(
    audio: Path,
    language: str | None,
    model_name: str,
    models_dir: Path,
    on_progress: Callable[[float], Awaitable[None]],
) -> tuple[list[Segment], str | None]:
    def work(stop: threading.Event, report: Callable[[float], None]):
        model = load_whisper(model_name, models_dir)
        segments_iter, info = model.transcribe(
            _decode_audio(audio),
            language=language,
            beam_size=5,
            vad_filter=True,  # skip music/silence: faster, and no phantom phrases
            condition_on_previous_text=False,  # prevents repetition loops on long videos
            word_timestamps=True,  # exact start/end of every word: lines land where the actor speaks
        )
        words: list[tuple[float, float, str]] = []
        for seg in segments_iter:
            if stop.is_set():
                raise _Stopped
            if _keep(seg) and seg.end > seg.start:
                if getattr(seg, "words", None):
                    words += [(float(w.start), float(w.end), w.word) for w in seg.words if w.end > w.start]
                else:
                    words.append((float(seg.start), float(seg.end), seg.text))
            if info.duration:
                report(min(seg.end / info.duration, 1.0))
        return sentences_from_words(words), info.language

    segments, detected = await _run_in_thread(work, on_progress)
    return _merge_duplicates(segments), detected


SENTENCE_END = (".", "!", "?", "…", "。", "！", "？", "»", '"')
MAX_SENTENCE_SECONDS = 15.0
MAX_SENTENCE_CHARS = 250
MAX_PAUSE = 1.5


# A break after . ! ? … followed by a space, or right after the CJK 。！？ (no space is used there).
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+(?=\S)|(?<=[。！？])")
_ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "st.", "jr.", "sr.", "vs.", "prof.", "т.", "г.", "ул.", "им.", "см."}


def split_sentences(text: str) -> list[str]:
    parts: list[str] = []
    for part in (p.strip() for p in _SENTENCE_SPLIT.split(text.strip())):
        if not part:
            continue
        if parts and parts[-1].split()[-1].lower() in _ABBREVIATIONS:  # "Mr. Smith" is one sentence
            parts[-1] = f"{parts[-1]} {part}"
        else:
            parts.append(part)
    return parts or [text]


def sentences_from_words(words: list[tuple[float, float, str]]) -> list[Segment]:
    """Cut the word stream into sentences with exact timing.

    Whisper's own segments are rough (often a sentence and a half, starting before the actor
    speaks); word timestamps give where each sentence really starts and ends.
    """
    result: list[Segment] = []
    current: list[tuple[float, float, str]] = []

    def flush() -> None:
        text = " ".join("".join(w for _, _, w in current).split())
        if current and has_words(text):
            result.append(Segment(current[0][0], current[-1][1], text))
        current.clear()

    for start, end, word in words:
        if current and (
            start - current[-1][1] > MAX_PAUSE  # a long pause: a new line, maybe another person
            or end - current[0][0] > MAX_SENTENCE_SECONDS
            or sum(len(w) for _, _, w in current) + len(word) > MAX_SENTENCE_CHARS
        ):
            flush()
        current.append((start, end, word))
        if word.strip().endswith(SENTENCE_END):
            flush()
    flush()
    return result


def merge_sentences(segments: list[Segment]) -> list[Segment]:
    """Join Whisper fragments into whole sentences.

    NLLB translates every piece on its own, without context, so a sentence cut in two
    is translated as two broken halves. Subtitles split long sentences back into cues.
    """
    merged: list[Segment] = []
    for seg in segments:
        last = merged[-1] if merged else None
        if (
            last is not None
            and last.speaker == seg.speaker  # never glue lines of two different people
            and not last.text.rstrip().endswith(SENTENCE_END)
            and seg.start - last.end <= MAX_PAUSE
            and seg.end - last.start <= MAX_SENTENCE_SECONDS
            and len(last.text) + len(seg.text) < MAX_SENTENCE_CHARS
        ):
            last.text = f"{last.text.rstrip()} {seg.text.lstrip()}"
            last.end = seg.end
        else:
            merged.append(Segment(seg.start, seg.end, seg.text, speaker=seg.speaker))
    return merged


async def translate(
    segments: list[Segment],
    source: Language,
    target: Language,
    model_repo: str,
    models_dir: Path,
    on_progress: Callable[[float], Awaitable[None]],
) -> None:
    if not source.nllb or not target.nllb:
        raise UnsupportedLanguageError(source.code if not source.nllb else target.code)

    # NLLB tends to drop the second sentence of a two-sentence input ("Hey, what's up? Long time
    # no see!" came back as just "Давно не виделись!"), so every sentence is translated on its own.
    pieces: list[tuple[int, str]] = [
        (index, sentence) for index, seg in enumerate(segments) for sentence in split_sentences(seg.text)
    ]

    def work(stop: threading.Event, report: Callable[[float], None]) -> None:
        translator, tokenizer = load_nllb(model_repo, models_dir)
        translated: dict[int, list[str]] = {}
        for offset in range(0, len(pieces), TRANSLATE_BATCH):
            if stop.is_set():
                raise _Stopped
            batch = pieces[offset:offset + TRANSLATE_BATCH]
            sources = [
                [source.nllb] + tokenizer.encode(text, add_special_tokens=False).tokens + ["</s>"]
                for _, text in batch
            ]
            results = translator.translate_batch(
                sources,
                target_prefix=[[target.nllb]] * len(batch),
                beam_size=5,
                max_decoding_length=256,
                repetition_penalty=1.1,
                no_repeat_ngram_size=4,  # NLLB sometimes loops on a phrase
            )
            for (index, original), res in zip(batch, results):
                tokens = res.hypotheses[0][1:]  # drop the target language token
                ids = [tokenizer.token_to_id(tok) for tok in tokens]
                text = tokenizer.decode([i for i in ids if i is not None], skip_special_tokens=True).strip()
                translated.setdefault(index, []).append(text or original)
            report(min(offset + TRANSLATE_BATCH, len(pieces)) / len(pieces))
        for index, seg in enumerate(segments):
            seg.translation = " ".join(translated.get(index, [])) or seg.text

    await _run_in_thread(work, on_progress)


def prefetch(whisper_model: str, nllb_repo: str, models_dir: Path) -> None:
    """Download and load both models, and translate a test phrase (used by the installer)."""
    models_dir.mkdir(parents=True, exist_ok=True)
    print(f"Whisper ({whisper_model})…", flush=True)
    load_whisper(whisper_model, models_dir)
    print(f"NLLB ({nllb_repo})…", flush=True)
    translator, tokenizer = load_nllb(nllb_repo, models_dir)
    tokens = ["rus_Cyrl"] + tokenizer.encode("Привет, как дела?", add_special_tokens=False).tokens + ["</s>"]
    result = translator.translate_batch([tokens], target_prefix=[["eng_Latn"]])[0].hypotheses[0][1:]
    ids = [tokenizer.token_to_id(t) for t in result]
    print("Проверка перевода: «Привет, как дела?» →", tokenizer.decode(ids, skip_special_tokens=True), flush=True)
