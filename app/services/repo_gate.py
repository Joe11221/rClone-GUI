"""Per-repository coordination between restic operations, in memory.

A readers/writer gate for each repository:

- **Shared holders** (backups; later restores and zip downloads) may overlap.
  restic itself lets them, since backup takes a non-exclusive lock.
- **Exclusive holders** (forget, prune, check, unlock) run one at a time and
  only once no shared holder remains. While one runs or waits, new shared
  holders wait, so a stream of backups can't starve maintenance.

Exclusive holders queue first come, first served. The app runs as one
process with gevent, so a plain dict and gevent events are enough: no stdlib
threading, and nothing survives a restart (restic's own locks do).
"""

import time
from contextlib import contextmanager

from gevent.event import Event


class _RepoState:
    __slots__ = ("shared", "exclusive", "exclusive_waiting", "changed")

    def __init__(self):
        self.shared = {}  # holder key -> label
        self.exclusive = None  # (holder key, label) while maintenance runs
        self.exclusive_waiting = []  # (holder key, label, priority), in turn order
        self.changed = Event()

    def idle(self):
        return not (self.shared or self.exclusive or self.exclusive_waiting)


class RepoGate:
    def __init__(self):
        self._repos = {}

    def _state(self, repo_id):
        state = self._repos.get(repo_id)
        if state is None:
            state = self._repos[repo_id] = _RepoState()
        return state

    def _notify(self, repo_id, state):
        """Wake everyone waiting on this repo; they re-check their condition."""
        old, state.changed = state.changed, Event()
        old.set()
        if state.idle():
            self._repos.pop(repo_id, None)

    # --- shared holders ---

    def shared_blocked(self, repo_id):
        """True if a shared holder would have to wait right now."""
        state = self._repos.get(repo_id)
        return bool(state and (state.exclusive or state.exclusive_waiting))

    def acquire_shared(self, repo_id, holder, label="", timeout=None, on_wait=None):
        """Join the repo's shared holders, waiting out any maintenance.

        ``on_wait`` is called once, before the first wait. Returns False if
        ``timeout`` (seconds) passed first.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        state = self._state(repo_id)
        waited = False
        while state.exclusive or state.exclusive_waiting:
            if not waited and on_wait is not None:
                on_wait()
            waited = True
            left = None if deadline is None else max(0, deadline - time.monotonic())
            if not state.changed.wait(left):
                return False
            state = self._state(repo_id)
        state.shared[holder] = label
        return True

    def release_shared(self, repo_id, holder):
        state = self._repos.get(repo_id)
        if state is None or holder not in state.shared:
            return
        del state.shared[holder]
        self._notify(repo_id, state)

    @contextmanager
    def shared(self, repo_id, holder, label="", on_wait=None):
        self.acquire_shared(repo_id, holder, label, on_wait=on_wait)
        try:
            yield
        finally:
            self.release_shared(repo_id, holder)

    # --- exclusive holders ---

    def acquire_exclusive(
        self, repo_id, holder, label="", timeout=None, on_wait=None, priority=0
    ):
        """Take the repo for one exclusive task (forget, prune, check, unlock).

        Joins the queue of exclusive tasks, then waits until it is first in
        line, no other exclusive task runs and every shared holder has left.
        From the moment it queues, new shared holders wait. ``on_wait`` is
        called once, before the first wait. Returns False if ``timeout``
        (seconds) passed first; the place in the queue is then given up.

        The queue is first come, first served within a ``priority``; a task
        goes ahead of waiting tasks with a lower one (a forget goes ahead of
        a prune, so the prune frees what the forget removed).
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        state = self._state(repo_id)
        entry = (holder, label, priority)
        position = next(
            (i for i, waiting in enumerate(state.exclusive_waiting) if waiting[2] < priority),
            len(state.exclusive_waiting),
        )
        state.exclusive_waiting.insert(position, entry)
        waited = False
        try:
            while not (
                state.exclusive is None
                and not state.shared
                and state.exclusive_waiting[0] is entry
            ):
                if not waited and on_wait is not None:
                    on_wait()
                waited = True
                left = None if deadline is None else max(0, deadline - time.monotonic())
                if not state.changed.wait(left):
                    self._leave_queue(repo_id, state, entry)
                    return False
        except BaseException:  # killed while waiting (GreenletExit, Timeout)
            self._leave_queue(repo_id, state, entry)
            raise
        state.exclusive_waiting.remove(entry)
        state.exclusive = entry
        # Others in the queue re-check; they still wait for this one.
        self._notify(repo_id, state)
        return True

    def _leave_queue(self, repo_id, state, entry):
        if entry in state.exclusive_waiting:
            state.exclusive_waiting.remove(entry)
        self._notify(repo_id, state)

    def release_exclusive(self, repo_id, holder):
        state = self._repos.get(repo_id)
        if state is None or state.exclusive is None or state.exclusive[0] != holder:
            return
        state.exclusive = None
        self._notify(repo_id, state)

    @contextmanager
    def exclusive(self, repo_id, holder, label="", timeout=None, on_wait=None, priority=0):
        """Yields True with the repo held, or False if the wait timed out."""
        acquired = self.acquire_exclusive(repo_id, holder, label, timeout, on_wait, priority)
        try:
            yield acquired
        finally:
            if acquired:
                self.release_exclusive(repo_id, holder)

    # --- inspection ---

    def holders(self, repo_id):
        """{"shared": [labels], "exclusive": label or None, "waiting": [labels]}."""
        state = self._repos.get(repo_id)
        if state is None:
            return {"shared": [], "exclusive": None, "waiting": []}
        return {
            "shared": list(state.shared.values()),
            "exclusive": state.exclusive[1] if state.exclusive else None,
            "waiting": [entry[1] for entry in state.exclusive_waiting],
        }
