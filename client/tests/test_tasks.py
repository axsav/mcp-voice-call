import re
import threading

from mcp_voice_call.tasks import TaskStore

from tests.fakes import FakeClock

WAIT_S = 3


def _store():
    return TaskStore(now=lambda: "2026-12-13T10:00:00Z")


def _wait_for(store, task_id, status):
    deadline = threading.Event()
    for _ in range(300):
        task = store.get(task_id)
        if task.status == status:
            return task
        deadline.wait(0.01)
    raise AssertionError(f"task stayed {store.get(task_id).status}")


def test_start_returns_a_working_task_that_is_already_in_the_store():
    gate = threading.Event()
    store = _store()
    task = store.start(lambda cancel: (gate.wait(WAIT_S), ({"v": 1}, None))[1])
    try:
        assert re.fullmatch(r"listen-[0-9a-f]{16}", task.id)
        assert store.get(task.id) is task
        assert task.status == "working" and store.running()
        assert task.view() == {"taskId": task.id, "status": "working", "createdAt": "2026-12-13T10:00:00Z",
                               "lastUpdatedAt": "2026-12-13T10:00:00Z", "ttlMs": None}
    finally:
        gate.set()
    _wait_for(store, task.id, "completed")
    assert not store.running()


def test_the_body_result_completes_the_task_and_commit_runs_on_the_first_fetch_only():
    commits = []
    store = _store()
    task = store.start(lambda cancel: ({"content": "hi"}, lambda: commits.append(1)))
    _wait_for(store, task.id, "completed")
    assert commits == []
    first = store.fetch(task.id)
    second = store.fetch(task.id)
    assert commits == [1]
    assert first["status"] == second["status"] == "completed"
    assert first["result"] == second["result"] == {"content": "hi"}
    assert task.result == {"content": "hi"}


def test_a_body_without_commit_is_fine():
    store = _store()
    task = store.start(lambda cancel: ({"x": 1}, None))
    _wait_for(store, task.id, "completed")
    assert store.fetch(task.id)["result"] == {"x": 1}


def test_fetch_of_a_working_task_has_no_result():
    gate = threading.Event()
    store = _store()
    task = store.start(lambda cancel: (gate.wait(WAIT_S), ({"v": 1}, None))[1])
    try:
        fetched = store.fetch(task.id)
        assert fetched["status"] == "working" and "result" not in fetched
    finally:
        gate.set()


def test_unknown_ids():
    store = _store()
    assert store.get("listen-nope") is None
    assert store.fetch("listen-nope") is None
    assert store.cancel("listen-nope") is False


def test_cancel_sets_the_event_marks_cancelled_and_never_commits():
    commits = []
    started, release = threading.Event(), threading.Event()

    def body(cancel):
        started.set()
        assert cancel.wait(WAIT_S)
        release.wait(WAIT_S)
        return {"late": True}, lambda: commits.append(1)

    store = _store()
    task = store.start(body)
    assert started.wait(WAIT_S)
    assert store.cancel(task.id) is True
    assert task.cancel_event.is_set() and task.status == "cancelled" and store.running()  # live until the body returns
    release.set()
    for _ in range(50):  # the body finishes after the cancel: its result is dropped
        threading.Event().wait(0.01)
    fetched = store.fetch(task.id)
    assert fetched["status"] == "cancelled" and "result" not in fetched
    assert commits == [] and task.result is None
    assert store.cancel(task.id) is True  # a second cancel is an acknowledgement


def test_cancel_racing_completion_cancel_wins_when_the_event_is_set_first():
    commits = []
    store = _store()
    reached = threading.Event()
    proceed = threading.Event()

    def body(cancel):
        reached.set()
        proceed.wait(WAIT_S)
        return {"done": True}, lambda: commits.append(1)

    task = store.start(body)
    assert reached.wait(WAIT_S)
    store.cancel(task.id)
    proceed.set()
    store.fetch(task.id)
    assert task.status == "cancelled" and commits == []


def test_cancel_after_completion_leaves_it_completed():
    store = _store()
    task = store.start(lambda cancel: ({"x": 1}, None))
    _wait_for(store, task.id, "completed")
    assert store.cancel(task.id) is True
    assert task.status == "completed"


def test_a_body_that_raises_fails_the_task_without_detail():
    def body(cancel):
        raise RuntimeError("secret words")

    store = _store()
    task = store.start(body)
    _wait_for(store, task.id, "failed")
    fetched = store.fetch(task.id)
    assert fetched["error"] == {"code": -32603, "message": "internal error"}
    assert "secret" not in str(fetched)
    assert not store.running()


def test_a_cancelled_task_is_live_until_its_body_returns():
    release = threading.Event()
    store = _store()
    task = store.start(lambda cancel: (release.wait(WAIT_S), ({}, None))[1])
    store.cancel(task.id)
    assert task.status == "cancelled" and store.running()
    release.set()
    for _ in range(300):
        if not store.running():
            break
        threading.Event().wait(0.01)
    assert not store.running() and task.status == "cancelled"


def _held(store):
    """A task whose body runs until the test ends it (or it is cancelled): (task, release)."""
    release = threading.Event()
    task = store.start(lambda cancel: (release.wait(WAIT_S), ({"late": True}, lambda: None))[1])
    return task, release


def test_a_working_task_still_polled_does_not_make_way():
    clock = FakeClock()
    store = TaskStore(now=lambda: "2026-12-13T10:00:00Z", clock=clock)
    task, release = _held(store)
    try:
        clock.advance(4)
        store.fetch(task.id)
        clock.advance(5)  # nine seconds old, polled five seconds ago
        assert store.make_way(5) is False
        assert task.status == "working" and not task.cancel_event.is_set()
    finally:
        release.set()


def test_a_cancelled_task_makes_way_while_its_body_still_runs():
    store = _store()
    task, release = _held(store)
    try:
        store.cancel(task.id)
        assert store.running() and store.make_way(5) is True
    finally:
        release.set()


def test_a_task_the_host_stopped_polling_makes_way_and_is_cancelled_for_good():
    clock = FakeClock()
    store = TaskStore(now=lambda: "2026-12-13T10:00:00Z", clock=clock)
    commits = []
    release = threading.Event()
    task = store.start(lambda cancel: (release.wait(WAIT_S), ({"late": True}, lambda: commits.append(1)))[1])
    clock.advance(5.5)
    assert store.make_way(5) is True
    assert task.status == "cancelled" and task.cancel_event.is_set()
    release.set()
    for _ in range(300):
        if not store.running():
            break
        threading.Event().wait(0.01)
    fetched = store.fetch(task.id)
    assert fetched["status"] == "cancelled" and "result" not in fetched and commits == []
