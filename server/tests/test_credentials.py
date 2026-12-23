import hmac
import re

from mvc_server import credentials
from mvc_server.credentials import CallCredentials, Grant, digest, new_call_id, new_token


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make(ringing_until=None):
    clock = Clock()
    return CallCredentials(clock, ringing_until=ringing_until), clock


def test_tokens_shape():
    for _ in range(20):
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", new_token())
        assert re.fullmatch(r"[A-Za-z0-9_-]{22}", new_call_id())
    assert len(digest("x")) == 32
    assert new_token() != new_token()


def test_open_ticket_single_use():
    creds, _ = make()
    _, ticket = creds.issue()
    first = creds.present("open", ticket)
    assert isinstance(first, Grant)
    assert creds.present("open", ticket) == "spent"


def test_open_ticket_expires_after_60s():
    creds, clock = make()
    _, ticket = creds.issue()
    clock.now += 61
    assert creds.present("open", ticket) == "spent"


def test_open_ticket_valid_at_60s():
    creds, clock = make()
    _, ticket = creds.issue()
    clock.now += 60
    assert isinstance(creds.present("open", ticket), Grant)


def test_join_takes_over_before_answer():
    creds, _ = make()
    join, ticket = creds.issue()
    first = creds.present("open", ticket)
    second = creds.present("join", join)
    assert isinstance(first, Grant) and isinstance(second, Grant)
    assert not creds.is_current(first.connection)
    assert creds.is_current(second.connection)
    third = creds.present("join", join)
    assert isinstance(third, Grant)
    assert not creds.is_current(second.connection)


def test_join_after_answer_refused():
    creds, _ = make()
    join, ticket = creds.issue()
    grant = creds.present("open", ticket)
    assert creds.answered(grant.connection) is True
    assert creds.present("join", join) == "already_answered"
    assert creds.is_current(grant.connection)


def test_open_after_answer_refused():
    creds, _ = make()
    join, ticket = creds.issue()
    grant = creds.present("join", join)
    creds.answered(grant.connection)
    assert creds.present("open", ticket) == "already_answered"


def test_answered_false_for_old_connection():
    creds, _ = make()
    join, _ = creds.issue()
    old = creds.present("join", join)
    creds.present("join", join)
    assert creds.answered(old.connection) is False
    assert isinstance(creds.present("join", join), Grant)  # still not final


def test_join_closed_after_ringing_stops():
    creds, clock = make(ringing_until=1120.0)
    join, _ = creds.issue()
    clock.now = 1121
    assert creds.present("join", join) == "closed"


def test_join_closed_after_stop_ringing():
    creds, _ = make()
    join, _ = creds.issue()
    creds.stop_ringing()
    assert creds.present("join", join) == "closed"


def test_stop_ringing_keeps_answered_resume():
    creds, _ = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    creds.answered(grant.connection)
    creds.stop_ringing()
    assert isinstance(creds.present("resume", grant.resume_secret), Grant)


def test_resume_after_drop_within_60s():
    creds, clock = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    creds.answered(grant.connection)
    creds.dropped(grant.connection)
    clock.now += 60
    again = creds.present("resume", grant.resume_secret)
    assert isinstance(again, Grant)
    assert again.resume_secret != grant.resume_secret
    assert creds.is_current(again.connection)
    assert not creds.is_current(grant.connection)


def test_resume_after_61s_refused():
    creds, clock = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    creds.answered(grant.connection)
    creds.dropped(grant.connection)
    clock.now += 61
    assert creds.present("resume", grant.resume_secret) == "closed"


def test_resume_while_connected_replaces():
    creds, clock = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    creds.answered(grant.connection)
    clock.now += 600
    again = creds.present("resume", grant.resume_secret)
    assert isinstance(again, Grant)
    assert not creds.is_current(grant.connection)


def test_dropped_of_old_connection_does_not_open_window():
    creds, clock = make()
    join, _ = creds.issue()
    old = creds.present("join", join)
    new = creds.present("join", join)
    creds.dropped(old.connection)
    clock.now += 600
    assert isinstance(creds.present("resume", new.resume_secret), Grant)


def test_previous_resume_valid_until_confirmed():
    creds, _ = make()
    join, _ = creds.issue()
    first = creds.present("join", join)
    creds.answered(first.connection)
    second = creds.present("resume", first.resume_secret)
    # the page never saw `joined` on the second connection: the old secret still works
    third = creds.present("resume", first.resume_secret)
    assert isinstance(third, Grant)
    fourth = creds.present("resume", third.resume_secret)
    creds.confirmed(fourth.connection)
    assert creds.present("resume", third.resume_secret) == "bad_secret"
    assert isinstance(creds.present("resume", fourth.resume_secret), Grant)
    assert second.resume_secret != third.resume_secret


def test_confirmed_ignores_old_connection():
    creds, _ = make()
    join, _ = creds.issue()
    first = creds.present("join", join)
    second = creds.present("resume", first.resume_secret)
    creds.confirmed(first.connection)
    assert isinstance(creds.present("resume", first.resume_secret), Grant)
    assert second.connection != first.connection


def test_join_voids_earlier_resume_secrets():
    creds, _ = make()
    join, _ = creds.issue()
    first = creds.present("join", join)
    creds.present("join", join)
    assert creds.present("resume", first.resume_secret) == "bad_secret"


def test_five_failures_close():
    creds, _ = make()
    join, _ = creds.issue()
    for _ in range(5):
        assert creds.present("join", "wrong") == "bad_secret"
    assert creds.present("join", join) == "closed"
    assert creds.present("resume", "wrong") == "closed"


def test_four_failures_still_open():
    creds, _ = make()
    join, _ = creds.issue()
    for _ in range(4):
        creds.present("resume", "wrong")
    assert isinstance(creds.present("join", join), Grant)


def test_wrong_kind_does_not_accept_other_token():
    creds, _ = make()
    join, ticket = creds.issue()
    assert creds.present("open", join) == "bad_secret"
    assert creds.present("join", ticket) == "bad_secret"


def test_ended_call_is_closed():
    creds, _ = make()
    join, _ = creds.issue()
    creds.end()
    assert creds.present("join", join) == "closed"


def test_compare_is_constant_time(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(credentials.hmac, "compare_digest", spy)
    creds, _ = make()
    join, _ = creds.issue()
    assert isinstance(creds.present("join", join), Grant)
    assert calls and all(isinstance(a, bytes) and isinstance(b, bytes) for a, b in calls)


def test_lone_surrogate_token_is_a_failure():
    creds, _ = make()
    creds.issue()
    assert creds.present("join", "\ud800") == "bad_secret"
    for _ in range(4):
        creds.present("join", "x")
    assert creds.present("join", "x") == "closed"


def test_non_string_token_is_a_failure():
    creds, _ = make()
    creds.issue()
    for _ in range(5):
        assert creds.present("resume", None) == "bad_secret"
    assert creds.present("resume", "x") == "closed"


def test_dropped_twice_does_not_extend_window():
    creds, clock = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    creds.dropped(grant.connection)
    clock.now += 50
    creds.dropped(grant.connection)
    clock.now += 50
    assert creds.present("resume", grant.resume_secret) == "closed"


def test_not_current_after_drop():
    creds, _ = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    creds.dropped(grant.connection)
    assert not creds.is_current(grant.connection)


def test_spent_tickets_are_not_counted():
    creds, _ = make()
    join, ticket = creds.issue()
    creds.present("open", ticket)
    for _ in range(5):
        assert creds.present("open", ticket) == "spent"
    assert isinstance(creds.present("join", join), Grant)  # not closed: no failure was counted


# --- move tickets ------------------------------------------------------------------

def answered_call():
    creds, clock = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    assert creds.answered(grant.connection)
    return creds, clock, grant


def test_move_ticket_only_after_answer():
    creds, _ = make()
    join, _ = creds.issue()
    grant = creds.present("join", join)
    ticket = creds.issue_move()
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket)
    assert creds.present("move", ticket) == "bad_secret"
    creds.answered(grant.connection)
    assert isinstance(creds.present("move", ticket), Grant)  # refused before the answer, not spent


def test_move_ticket_one_use_and_60s():
    creds, clock, _ = answered_call()
    ticket = creds.issue_move()
    assert isinstance(creds.present("move", ticket), Grant)
    for _ in range(5):
        assert creds.present("move", ticket) == "spent"
    late = creds.issue_move()
    clock.now += 61
    assert creds.present("move", late) == "spent"
    assert isinstance(creds.present("move", creds.issue_move()), Grant)  # five spent tries closed nothing


def test_move_ticket_valid_at_60s():
    creds, clock, _ = answered_call()
    ticket = creds.issue_move()
    clock.now += 60
    assert isinstance(creds.present("move", ticket), Grant)


def test_new_move_ticket_voids_the_old():
    creds, _, _ = answered_call()
    old = creds.issue_move()
    new = creds.issue_move()
    assert creds.present("move", old) == "bad_secret"
    assert isinstance(creds.present("move", new), Grant)


def test_a_wrong_move_ticket_counts_as_a_failure():
    creds, _, _ = answered_call()
    creds.issue_move()
    for _ in range(5):
        assert creds.present("move", new_token()) == "bad_secret"
    assert creds.present("move", creds.issue_move()) == "closed"


def test_a_move_ticket_is_no_open_ticket():
    creds, _, _ = answered_call()
    ticket = creds.issue_move()
    assert creds.present("open", ticket) == "bad_secret"
    assert creds.present("resume", ticket) == "bad_secret"


def test_a_move_keeps_a_resume_secret_per_page():
    creds, _, held = answered_call()
    moved = creds.present("move", creds.issue_move())
    assert moved.page != held.page
    assert creds.is_current(held.connection) and creds.is_current(moved.connection)
    creds.dropped(held.connection)
    back = creds.present("resume", held.resume_secret)
    assert isinstance(back, Grant) and back.page == held.page
    again = creds.present("resume", moved.resume_secret)
    assert isinstance(again, Grant) and again.page == moved.page
    assert creds.is_current(back.connection) and creds.is_current(again.connection)


def test_a_forgotten_page_cannot_resume():
    creds, _, held = answered_call()
    moved = creds.present("move", creds.issue_move())
    creds.forget(held.page)
    assert creds.present("resume", held.resume_secret) == "bad_secret"
    assert not creds.is_current(held.connection)
    assert isinstance(creds.present("resume", moved.resume_secret), Grant)


def test_resume_window_is_per_page():
    creds, clock, held = answered_call()
    moved = creds.present("move", creds.issue_move())
    creds.dropped(held.connection)
    clock.now += 61
    assert creds.present("resume", held.resume_secret) == "closed"
    assert isinstance(creds.present("resume", moved.resume_secret), Grant)  # still connected: no window runs


def test_a_grant_does_not_show_its_resume_secret_when_printed():
    grant = Grant(1, "resume-secret-value")
    assert "resume-secret-value" not in repr(grant) and "resume-secret-value" not in str(grant)
    assert grant.resume_secret == "resume-secret-value"
