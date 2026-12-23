from mvc_server.budgets import (
    AUDIO_BURST_BYTES,
    MAX_FRAME_BYTES,
    MIN_AUDIO_CHARGE,
    TEXT_BURST,
    PendingSlots,
    SocketBudget,
)

FRAME = 640  # one 20 ms frame of 16 kHz 16-bit mono: real time is 32,000 bytes/s


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_real_time_audio_passes_for_10_minutes():
    clock = FakeClock()
    budget = SocketBudget(clock)
    for _ in range(600 * 50):
        assert budget.audio(FRAME) == "pass"
        clock.advance(0.02)


def test_six_second_burst_passes():
    budget = SocketBudget(FakeClock())
    for _ in range(AUDIO_BURST_BYTES // FRAME):
        assert budget.audio(FRAME) == "pass"


def test_excess_dropped_not_closed():
    clock = FakeClock()
    budget = SocketBudget(clock)
    results = []
    # twice real time (64,000 bytes/s with the burst spent) for 30 s: excess is dropped, never closed
    for _ in range(30 * 50):
        results.append(budget.audio(2 * FRAME))
        clock.advance(0.02)
    assert "close" not in results
    assert "pass" in results


def test_sustained_3x_closes_after_about_13s():
    clock = FakeClock()
    budget = SocketBudget(clock)
    closed_at = None
    for i in range(30 * 50):
        if budget.audio(3 * FRAME) == "close":
            closed_at = i * 0.02
            break
        clock.advance(0.02)
    assert closed_at is not None
    assert 11 <= closed_at <= 15


def test_wire_speed_flood_closes_quickly():
    budget = SocketBudget(FakeClock())
    results = [budget.audio(FRAME) for _ in range(2000)]
    assert results.index("close") < 1000
    assert "drop" in results


def test_tiny_frames_cost_min_charge():
    budget = SocketBudget(FakeClock())
    passed = 0
    while budget.audio(0) == "pass":
        passed += 1
    assert passed == AUDIO_BURST_BYTES // MIN_AUDIO_CHARGE


def test_oversize_message_closes():
    budget = SocketBudget(FakeClock())
    assert budget.audio(MAX_FRAME_BYTES) == "pass"
    assert budget.audio(MAX_FRAME_BYTES + 1) == "close"
    assert budget.text(MAX_FRAME_BYTES) == "pass"
    assert budget.text(MAX_FRAME_BYTES + 1) == "close"


def test_text_burst_then_close():
    clock = FakeClock()
    budget = SocketBudget(clock)
    for _ in range(TEXT_BURST):
        assert budget.text() == "pass"
    assert budget.text() == "close"


def test_text_refills_at_rate():
    clock = FakeClock()
    budget = SocketBudget(clock)
    for _ in range(TEXT_BURST):
        budget.text()
    clock.advance(1.0)
    for _ in range(20):
        assert budget.text() == "pass"
    assert budget.text() == "close"


def test_pending_slots_cap():
    slots = PendingSlots(limit=2)
    assert slots.try_take()
    assert slots.try_take()
    assert not slots.try_take()
    slots.release()
    assert slots.try_take()


def test_pending_slots_release_never_exceeds_limit():
    slots = PendingSlots(limit=1)
    slots.release()
    assert slots.try_take()
    assert not slots.try_take()


def test_pending_slots_default_limit():
    slots = PendingSlots()
    assert all(slots.try_take() for _ in range(32))
    assert not slots.try_take()
