from mvc_server.guard import FailureGate


class Now:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def test_no_delay_until_free_failures_used():
    gate = FailureGate(Now())
    for _ in range(10):
        gate.record_failure()
    assert gate.delay_s() == 0
    gate.record_failure()
    assert gate.delay_s() == 0.25
    gate.record_failure()
    assert gate.delay_s() == 0.5


def test_delay_capped_and_window_slides():
    now = Now()
    gate = FailureGate(now)
    for _ in range(30):
        gate.record_failure()
    assert gate.delay_s() == 5.0
    now.t += 61
    assert gate.delay_s() == 0


def test_a_flood_keeps_the_record_bounded_and_the_delay_at_max():
    gate = FailureGate(Now())
    for _ in range(100_000):
        gate.record_failure()
    assert len(gate._times) <= 10 + 64
    assert gate.delay_s() == 5.0
