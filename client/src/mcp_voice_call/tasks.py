"""The task store: background tasks of the MCP tasks extension, kept in memory for the life of the process.

A task runs a body on a daemon thread. The body gets a cancel event and returns (tool_result, commit): the result a
tools/call would have answered, and an optional step to run once the host has fetched that result (so a call's words are
only marked as delivered when the host really took them). Cancelling a task is cooperative: the event is set, the task
reads cancelled at once, and whatever the body returns afterwards is dropped and never committed. A working task the
host has stopped polling (it left it behind, for example on /clear) gives way to a new one the same way.
"""

import dataclasses
import datetime
import secrets
import threading
import time
from collections.abc import Callable

_INTERNAL_ERROR = {"code": -32603, "message": "internal error"}  # never the exception text: it may hold call content


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclasses.dataclass
class Task:
    id: str
    created_at: str
    updated_at: str
    status: str = "working"  # working, completed, failed or cancelled; the last three are final
    result: dict | None = None
    error: dict | None = None
    cancel_event: threading.Event = dataclasses.field(default_factory=threading.Event)
    commit: Callable[[], None] | None = dataclasses.field(default=None, repr=False)  # runs on the first fetch
    body_returned: bool = False  # a cancelled task reads cancelled at once but is live until its body has returned
    polled_at: float = 0.0  # when the host last fetched it (on the store's clock); its start counts as a fetch

    def view(self) -> dict:
        return {"taskId": self.id, "status": self.status, "createdAt": self.created_at,
                "lastUpdatedAt": self.updated_at, "ttlMs": None}


class TaskStore:
    def __init__(self, now: Callable[[], str] = utc_now, clock: Callable[[], float] = time.monotonic):
        self._now = now
        self._clock = clock
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {}

    def start(self, body: Callable[[threading.Event], tuple[dict, Callable[[], None] | None]]) -> Task:
        """Stores a working task and runs the body on a thread. The task is queryable before this returns."""
        stamp = self._now()
        task = Task(id="listen-" + secrets.token_hex(8), created_at=stamp, updated_at=stamp, polled_at=self._clock())
        with self._lock:
            self._tasks[task.id] = task
        threading.Thread(target=self._run, args=(task, body), name=f"mcp-voice-call-{task.id}", daemon=True).start()
        return task

    def _run(self, task, body):
        result = commit = error = None
        try:
            result, commit = body(task.cancel_event)
        except Exception:  # noqa: BLE001 - the message may hold call content: the host gets none
            error = _INTERNAL_ERROR
        with self._lock:
            task.body_returned = True
            if task.status != "working":
                return  # cancelled while the body ran
            if task.cancel_event.is_set():
                task.status = "cancelled"
            elif error is not None:
                task.status, task.error = "failed", error
            else:
                task.status, task.result, task.commit = "completed", result, commit
            task.updated_at = self._now()

    def get(self, task_id) -> Task | None:
        with self._lock:
            return self._tasks.get(task_id)

    def fetch(self, task_id) -> dict | None:
        """The tasks/get result body. The first fetch of a completed task runs its commit, once."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            task.polled_at = self._clock()
            body = task.view()
            commit, task.commit = task.commit, None
            if task.status == "completed":
                body["result"] = task.result
            elif task.status == "failed":
                body["error"] = task.error
        if commit is not None:
            commit()
        return body

    def cancel(self, task_id) -> bool:
        """Asks the task to stop. False only for an unknown id; a task already final stays as it is."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return False
            if task.status == "working":
                task.cancel_event.set()
                task.status, task.updated_at = "cancelled", self._now()
            return True

    def make_way(self, unpolled_s: float) -> bool:
        """Whether a new task may start: not while a working task is still polled (fetched within the last `unpolled_s`
        seconds). A working task the host stopped polling is cancelled here, for good: its body is told to stop and its
        result is dropped, never committed. A cancelled task whose body still runs is no obstacle."""
        with self._lock:
            now = self._clock()
            working = [task for task in self._tasks.values() if task.status == "working"]
            if any(now - task.polled_at <= unpolled_s for task in working):
                return False
            for task in working:
                task.cancel_event.set()
                task.status, task.updated_at = "cancelled", self._now()
            return True

    def running(self) -> bool:
        """Whether a body is still running, a cancelled one included."""
        with self._lock:
            return any(not task.body_returned for task in self._tasks.values())
