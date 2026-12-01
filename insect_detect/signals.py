"""Process signals for running under systemd.

SIGTERM (``systemctl stop``) and SIGINT (Ctrl+C) request a clean stop.
SIGUSR1 (``systemctl kill -s USR1 <unit>``) logs a status line.
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)

URGENT_REASONS = frozenset({"SIGTERM", "SIGINT", "supervisor_stop", "low_battery"})


class StopFlag:
    def __init__(self, status: Callable[[], str] | None = None) -> None:
        self.event = threading.Event()
        self.reason = ""
        self.status = status

    def install(self) -> StopFlag:
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)
        signal.signal(signal.SIGUSR1, self._on_status)
        return self

    def stop(self, reason: str) -> None:
        # A later urgent reason (e.g. SIGTERM while finishing after latch-off)
        # replaces a normal one so slow cleanup is cut short.
        if not self.event.is_set() or (reason in URGENT_REASONS and not self.urgent):
            self.reason = reason
            self.event.set()

    @property
    def urgent(self) -> bool:
        """Stopped because the process/Pi is going down: skip slow cleanup work."""
        return self.reason in URGENT_REASONS

    def is_set(self) -> bool:
        return self.event.is_set()

    def wait(self, timeout: float) -> bool:
        return self.event.wait(timeout)

    def _on_stop(self, signum: int, _frame: object) -> None:
        name = signal.Signals(signum).name
        log.info("Received %s, stopping", name)
        self.stop(name)

    def _on_status(self, _signum: int, _frame: object) -> None:
        log.info("Status: %s", self.status() if self.status else "running")
