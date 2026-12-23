import asyncio
import json

import httpx
import pytest
from mvc_server.call import TtsFailed
from mvc_server.speech import HttpStt, HttpTts, SttFailed


async def test_stt_refuses_an_oversized_response():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"{" + b" " * 70_000 + b"}"))
    async with httpx.AsyncClient(transport=transport) as c:
        with pytest.raises(SttFailed):
            await HttpStt("http://stt", c).transcribe(b"\x00" * 640, ("en", "de"), "")

async def test_stt_uses_the_timeout_it_is_given():
    seen = []

    def handler(req):
        seen.append(req.extensions["timeout"]["read"])
        return httpx.Response(200, json={"text": "hi", "language": "en"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await HttpStt("http://stt", c, timeout_s=60).transcribe(b"\x00" * 640, ("en",), "")
        await HttpStt("http://stt", c).transcribe(b"\x00" * 640, ("en",), "")
    assert seen == [60, 15]

async def test_stt_sends_beam_only_when_it_is_not_5():
    seen = []

    def handler(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200, json={"text": "hi", "language": "en"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await HttpStt("http://stt", c).transcribe(b"\x00" * 640, ("en",), "")
        await HttpStt("http://stt", c).transcribe(b"\x00" * 640, ("en",), "", 5)
        await HttpStt("http://stt", c).transcribe(b"\x00" * 640, ("en",), "", 1)
    assert "beam" not in seen[0] and "beam" not in seen[1] and seen[2]["beam"] == "1"


async def test_stt_gives_up_after_its_timeout():
    async def handler(req):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"text": "hi", "language": "en"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(SttFailed):
            await HttpStt("http://stt", c, timeout_s=0.05).transcribe(b"\x00" * 640, ("en",), "")


async def test_tts_refuses_an_empty_body():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b""))
    async with httpx.AsyncClient(transport=transport) as c:
        with pytest.raises(TtsFailed):
            async for _ in HttpTts("http://tts", c).stream("Hi.", "af_heart"):
                pass

async def test_tts_stops_after_60_seconds_of_audio():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"\x00" * 3_000_000))
    async with httpx.AsyncClient(transport=transport) as c:
        with pytest.raises(TtsFailed):
            async for _ in HttpTts("http://tts", c).stream("Hi.", "af_heart"):
                pass

async def test_tts_sends_speed_only_when_it_is_not_1():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, content=b"\x00" * 100)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        for args in ((), (1.0,), (1.2,)):
            async for _ in HttpTts("http://tts", c).stream("Hi.", "af_heart", *args):
                pass
    assert "speed" not in seen[0] and "speed" not in seen[1] and seen[2]["speed"] == 1.2


async def test_tts_voices_returns_the_service_list():
    body = {"default": "af_heart", "voices": [{"id": "af_heart", "name": "Heart", "accent": "American", "gender": "female"}]}
    seen = []
    def handler(req):
        seen.append(req.url.path); return httpx.Response(200, json=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await HttpTts("http://tts/", c).voices() == body
    assert seen == ["/voices"]

@pytest.mark.parametrize("response", [httpx.Response(500), httpx.Response(200, content=b"nope"),
                                      httpx.Response(200, json={"default": "x"})])
async def test_tts_voices_failures_are_tts_failed(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response)) as c:
        with pytest.raises(TtsFailed):
            await HttpTts("http://tts", c).voices()
