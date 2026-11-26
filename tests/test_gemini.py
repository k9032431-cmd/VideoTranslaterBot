"""Gemini as the local-mode translator, against a local stand-in for its OpenAI-compatible API."""

import json
import shutil
import socket
from pathlib import Path

import pytest
from aiohttp import web

from bot.pipeline import gemini, translate
from bot.pipeline.job import JobParams, run_job

from . import test_local
from .test_pipeline_e2e import _make_video, _report

_local_config = test_local._local_config
fake_models = test_local.fake_models  # the fake Whisper/NLLB fixture, reused here

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_newest_flash_model_is_picked():
    ids = ["models/gemini-2.5-flash", "models/gemini-3.7-flash", "models/gemini-3.7-flash-lite",
           "models/gemini-3.10-flash-preview-tts", "models/gemini-3.7-pro", "models/gemini-3.10-flash-image"]
    assert gemini.newest_flash(ids) == "gemini-3.7-flash"
    assert gemini.newest_flash(["models/embedding-001"]) is None


def test_reply_in_code_fences_is_understood():
    reply = 'Here you go:\n```json\n{"translations": [{"id": 0, "text": "Привет"}]}\n```'
    assert translate.parse_reply(reply) == {"translations": [{"id": 0, "text": "Привет"}]}


@pytest.fixture
async def fake_gemini():
    state = {"requests": [], "limited": False}

    async def models(request):
        return web.json_response({"object": "list", "data": [
            {"id": "models/gemini-2.5-flash", "object": "model", "owned_by": "google"},
            {"id": "models/gemini-3.7-flash", "object": "model", "owned_by": "google"},
        ]})

    async def chat(request):
        body = await request.json()
        state["requests"].append(body)
        if state["limited"]:
            return web.json_response({"error": {"message": "Quota exceeded", "code": 429}}, status=429)
        lines = json.loads(body["messages"][1]["content"])["lines"]
        reply = {"translations": [{"id": line["id"], "text": f"GEMINI: {line['text']}"} for line in lines]}
        content = "```json\n" + json.dumps(reply, ensure_ascii=False) + "\n```"
        return web.json_response({
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        })

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    translator = gemini.GeminiTranslator("test-key", base_url=f"http://127.0.0.1:{port}/v1/")
    translator.client = translator.client.with_options(max_retries=0)
    state["translator"] = translator
    yield state
    await translator.close()
    await runner.cleanup()


@needs_ffmpeg
async def test_gemini_translates_with_context_and_line_lengths(tmp_path: Path, fake_gemini, fake_models):
    video = tmp_path / "in.mp4"
    _make_video(video)
    work = tmp_path / "work"
    work.mkdir()
    result = await run_job(None, _local_config(tmp_path), JobParams(video, work, "ru", "en", "subtitles"), _report,
                           gemini=fake_gemini["translator"])
    assert result.translator == "gemini"
    srt = result.srt.read_text(encoding="utf-8")
    assert "GEMINI: Привет, как дела?" in srt
    request = fake_gemini["requests"][0]
    assert request["model"] == "gemini-3.7-flash"  # picked from the live list
    assert "Russian" in request["messages"][0]["content"] and "English" in request["messages"][0]["content"]


@needs_ffmpeg
async def test_gemini_limit_falls_back_to_local_translator(tmp_path: Path, fake_gemini, fake_models):
    fake_gemini["limited"] = True
    video = tmp_path / "in.mp4"
    _make_video(video)
    work = tmp_path / "work"
    work.mkdir()
    result = await run_job(None, _local_config(tmp_path), JobParams(video, work, "ru", "en", "subtitles"), _report,
                           gemini=fake_gemini["translator"])
    assert result.translator == "nllb"
    assert "EN Привет, как дела?" in result.srt.read_text(encoding="utf-8")  # the fake NLLB's output
