"""Secrets that let a page into one call: open ticket, join secret, move ticket, resume secrets (spec section 7.1).

Pure logic, no I/O. Only SHA-256 digests are kept, and every comparison goes through hmac.compare_digest.
"""
import base64
import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

Kind = Literal["open", "join", "resume", "move"]
Refusal = Literal["bad_secret", "spent", "already_answered", "closed"]

OPEN_TICKET_TTL_S = 60.0
MOVE_TICKET_TTL_S = 60.0
RESUME_WINDOW_S = 60.0
MAX_FAILURES = 5


@dataclass(frozen=True)
class Grant:
    connection: int
    resume_secret: str = field(repr=False)
    page: int = 0  # the page this connection belongs to: the same across its resumes


@dataclass
class _Page:
    """One page's hold on the call: its live connection, if any, and its resume secrets."""
    connection: "int | None" = None
    resume: "bytes | None" = None
    previous: "bytes | None" = None  # kept until the new connection's first message
    dropped_at: "float | None" = None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_token() -> str:
    return _b64(secrets.token_bytes(32))


def new_call_id() -> str:
    return _b64(secrets.token_bytes(16))


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


class CallCredentials:
    """The credentials of one call. Not thread-safe: use from the event loop.

    The join secret works while the call rings: until `answered`, `stop_ringing`, or the optional `ringing_until`
    deadline (same clock as `clock`), whichever comes first. A move ticket works only once the call is answered; it
    adds a page, and each page keeps its own resume secret, so either of two pages can come back after a drop.
    """

    def __init__(self, clock: Callable[[], float], *, ringing_until: "float | None" = None):
        self._clock = clock
        self._ringing_until = ringing_until
        self._ringing = True
        self._ended = False
        self._join: bytes | None = None
        self._ticket: bytes | None = None
        self._ticket_expires = 0.0
        self._ticket_spent = False
        self._move: bytes | None = None
        self._move_expires = 0.0
        self._move_spent = False
        self._pages: dict[int, _Page] = {}
        self._failures = 0
        self._counter = 0
        self._final = False

    def issue(self) -> tuple[str, str]:
        """Returns (join_secret, open_ticket)."""
        join, ticket = new_token(), new_token()
        self._join, self._ticket = digest(join), digest(ticket)
        self._ticket_expires = self._clock() + OPEN_TICKET_TTL_S
        self._ticket_spent = False
        return join, ticket

    def issue_move(self) -> str:
        """A one-time ticket that moves the answered call to another page; it replaces any earlier one."""
        ticket = new_token()
        self._move = digest(ticket)
        self._move_expires = self._clock() + MOVE_TICKET_TTL_S
        self._move_spent = False
        return ticket

    def stop_ringing(self) -> None:
        self._ringing = False

    def end(self) -> None:
        self._ended = True

    def present(self, kind: Kind, token: str) -> "Grant | Refusal":
        now = self._clock()
        if self._ended or self._failures >= MAX_FAILURES:
            return "closed"
        if not isinstance(token, str):
            return self._fail()
        given = digest(token)
        if kind == "resume":
            return self._resume_with(given, now)
        if kind == "move":
            return self._move_with(given, now)
        if kind == "join":
            if not self._ringing_now(now):
                return "closed"
            matched = self._same(given, self._join)
            usable = matched
        elif kind == "open":
            matched = self._same(given, self._ticket)
            usable = matched and not self._ticket_spent and now <= self._ticket_expires
        else:
            return "bad_secret"
        if not matched:
            return self._fail()
        if self._final:
            return "already_answered"
        if not usable:
            return "spent"  # a right but spent or expired ticket is no guess, so it is not counted
        if kind == "open":
            self._ticket_spent = True
        self._pages.clear()  # a join or open takes the call over: earlier resume secrets are void
        return self._begin()

    def _move_with(self, given: bytes, now: float) -> "Grant | Refusal":
        if not self._same(given, self._move):
            return self._fail()
        if not self._final:
            return "bad_secret"  # a move is for an answered call; the right ticket is no guess, so it is not counted
        if self._move_spent or now > self._move_expires:
            return "spent"
        self._move_spent = True
        return self._begin()

    def _resume_with(self, given: bytes, now: float) -> "Grant | Refusal":
        found = None
        for id, page in self._pages.items():
            # every secret is compared, never short-circuited
            current = self._same(given, page.resume)
            previous = self._same(given, page.previous)
            if (current or previous) and found is None:
                found = id
        if found is None:
            return self._fail()
        page = self._pages[found]
        if page.dropped_at is not None and now - page.dropped_at > RESUME_WINDOW_S:
            return "closed"
        page.previous = given
        return self._begin(found)

    def _begin(self, page_id: "int | None" = None) -> Grant:
        """A new connection, for the page `page_id` or for a new page."""
        self._counter += 1
        if page_id is None:
            page_id = self._counter
            self._pages[page_id] = _Page()
        page = self._pages[page_id]
        page.connection = self._counter
        page.dropped_at = None
        resume = new_token()
        page.resume = digest(resume)
        return Grant(self._counter, resume, page_id)

    def _ringing_now(self, now: float) -> bool:
        if self._final:
            return True  # the caller answers with already_answered
        if not self._ringing:
            return False
        return self._ringing_until is None or now <= self._ringing_until

    def _fail(self) -> Refusal:
        self._failures += 1
        return "bad_secret"

    @staticmethod
    def _same(given: bytes, stored: "bytes | None") -> bool:
        return stored is not None and hmac.compare_digest(given, stored)

    def _page_of(self, connection: int) -> "_Page | None":
        return next((p for p in self._pages.values() if p.connection == connection), None)

    def answered(self, connection: int) -> bool:
        if not self.is_current(connection):
            return False
        self._final = True
        return True

    def confirmed(self, connection: int) -> None:
        """The page's first message on `connection`: it holds the new resume secret, so the previous one is retired."""
        page = self._page_of(connection)
        if page is not None:
            page.previous = None

    def dropped(self, connection: int) -> None:
        page = self._page_of(connection)
        if page is not None:
            page.connection = None
            if page.dropped_at is None:
                page.dropped_at = self._clock()

    def forget(self, page: int) -> None:
        """The page was closed for good (a third page took the call): its resume secrets are void."""
        self._pages.pop(page, None)

    def is_current(self, connection: int) -> bool:
        return self._page_of(connection) is not None
