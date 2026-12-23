"""The live calls of this process."""
import asyncio
import logging
import time
from collections.abc import Callable

from mvc_server.call import Call
from mvc_server.config import Settings

log = logging.getLogger(__name__)

_FORGET_AFTER_S = 60


class TooManyCalls(Exception): ...
class CallExists(Exception): ...


class CallRegistry:
    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic):
        self._settings = settings
        self._clock = clock
        self._calls: dict = {}

    def create(self, id: str, *, caller: str, reason: "str | None", languages: tuple, ring_timeout_s: int,
               quiet_timeout_s: int, owner_pid: "int | None" = None,
               key_name: "str | None" = None, speakable: tuple = ("en",), voices: "dict | None" = None) -> Call:
        if id in self._calls:
            raise CallExists(id)
        if self.live() >= self._settings.max_live_calls:
            raise TooManyCalls()
        call = Call(id, caller=caller, reason=reason, languages=languages, ring_timeout_s=ring_timeout_s,
                    quiet_timeout_s=quiet_timeout_s, settings=self._settings, clock=self._clock, owner_pid=owner_pid,
                    key_name=key_name, speakable=speakable, voices=voices)
        self._calls[id] = call
        return call

    def get(self, id: str, key_name: "str | None" = None) -> "Call | None":
        """The call with this id. With `key_name`, only when that key made it: another key's call is not found."""
        call = self._calls.get(id)
        if call is not None and key_name is not None and call.key_name != key_name:
            return None
        return call

    def for_session(self, session_id: str, key_name: "str | None" = None) -> "Call | None":
        """The live call bound to this agent session, if any (only this key's calls, when a key is given)."""
        return next((c for c in self._calls.values() if c.status != "ended" and c.session_id == session_id
                     and (key_name is None or c.key_name == key_name)), None)

    def for_owner(self, key_name: str, owner_pid: int) -> "Call | None":
        """The live call this key made for this Claude Code process, if any. Process ids repeat across machines, so
        the pid alone says nothing."""
        return next((c for c in self._calls.values() if c.status != "ended" and c.key_name == key_name
                     and c.owner_pid == owner_pid), None)

    def end_for_key(self, key_name: str, reason: str) -> list[str]:
        """End every live call made with this key; the ids of the calls ended."""
        ended = []
        for id, call in self._calls.items():
            if call.status != "ended" and call.key_name == key_name:
                call.end(reason)
                ended.append(id)
        return ended

    def live(self) -> int:
        return sum(1 for c in self._calls.values() if c.status != "ended")

    async def run_reaper(self, interval: float = 1.0) -> None:
        while True:
            await asyncio.sleep(interval)
            now = self._clock()
            for id, call in list(self._calls.items()):
                was = call.status
                try:
                    call.tick()
                except Exception as e:  # noqa: BLE001 - one broken call must not stop the timers of the others
                    log.error("call %s: tick failed: %s", id, type(e).__name__, extra={"call_id": id})
                if was != "ended" and call.status == "ended":  # the server's own timers ended it: say why
                    log.info("call %s: ended (%s)", id, call.ended_reason, extra={"call_id": id})
                if call.ended_at is not None and now - call.ended_at > _FORGET_AFTER_S:
                    del self._calls[id]
