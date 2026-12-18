"""Runs one slow action at a time outside the request that started it.

Searching the job sites takes minutes, longer than a browser will wait for a
page, so those actions run in a thread and the page polls until they finish.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

Outcome = tuple[str, str]  # (message, "ok" or "error")


@dataclass
class TaskRunner:
    background: bool = True  # tests run tasks inline
    running: str | None = None
    outcome: Outcome | None = None

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def start(self, label: str, work: Callable[[], Outcome]) -> bool:
        """False if something is already running."""
        with self._lock:
            if self.running:
                return False
            self.running = label
        if self.background:
            threading.Thread(target=self._run, args=(work,), daemon=True).start()
        else:
            self._run(work)
        return True

    def _run(self, work: Callable[[], Outcome]) -> None:
        try:
            outcome = work()
        except Exception as exc:
            logger.exception("%s failed", self.running)
            outcome = (
                f"That didn't finish ({type(exc).__name__}). Details are in the terminal.",
                "error",
            )
        with self._lock:
            self.outcome, self.running = outcome, None

    def take_outcome(self) -> Outcome | None:
        """The last finished task's message, once."""
        with self._lock:
            outcome, self.outcome = self.outcome, None
        return outcome
