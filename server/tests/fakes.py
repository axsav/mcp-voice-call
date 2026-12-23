"""Speech fakes shared by the session and API tests."""
import asyncio

from mvc_server.call import TtsFailed
from mvc_server.speech import SttFailed, Transcript

SPEECH, SILENCE = b"\x01\x00" * 320, b"\x00\x00" * 320      # FakeVad looks at the first byte
CHUNK = b"\x00" * 1920                                      # 40 ms of 24 kHz audio

class FakeVad:
    def prob(self, frame): return 0.9 if frame[0] == 1 else 0.0

class FakeStt:
    text, fail, probes = "hello", False, 0
    def __init__(self): self.beams = []                         # the beam size of every transcription asked for
    async def transcribe(self, pcm16, languages, prompt, beam=5):
        self.beams.append(beam)
        if self.fail: raise SttFailed("down")
        return Transcript(self.text, "en", 210)
    async def healthy(self):
        self.probes += 1; return not self.fail

class FakeTts:
    chunks, delay, fail, probes = 2, 0.0, False, 0
    audio = None                                            # PCM16 at 24 kHz to speak, in place of the silent chunks
    def __init__(self):
        self.asked, self.spoken_in, self.speeds = [], [], []   # every text asked for, in which voice, how fast
        self.voice_list = {"default": "af_heart", "defaults": {"en": "af_heart"}, "voices": [   # what GET /voices answers
            {"id": "af_heart", "name": "Heart", "language": "en", "accent": "American", "gender": "female"},
            {"id": "bm_george", "name": "George", "language": "en", "accent": "British", "gender": "male"}]}
    async def stream(self, text, voice, speed=1.0):
        self.asked.append(text); self.spoken_in.append(voice); self.speeds.append(speed)
        if self.fail: raise TtsFailed("down")
        if self.audio is not None:
            for i in range(0, len(self.audio), len(CHUNK)):
                await asyncio.sleep(self.delay); yield self.audio[i:i + len(CHUNK)]
            return
        for _ in range(self.chunks):
            await asyncio.sleep(self.delay); yield CHUNK
    async def healthy(self):
        self.probes += 1; return not self.fail
    async def voices(self):
        if self.fail: raise TtsFailed("down")
        return self.voice_list
