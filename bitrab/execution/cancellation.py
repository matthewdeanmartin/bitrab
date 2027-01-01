"""Ways a running job can be told to stop: Ctrl-C for the whole run, or "cancel" for one job.

Only the main process reliably learns about Ctrl-C.  Worker threads never receive
``KeyboardInterrupt``, and shells run detached from the terminal on POSIX.  So the
main process records the request here, and every running job polls for it.

Pool worker processes cannot see this module's state in the parent, so they share a
``multiprocessing`` event that the pool hands them at start-up.
"""

from __future__ import annotations

import signal
import threading
from typing import Any

interrupt_requested = threading.Event()

# The event shared between a run and its pool worker processes, on both sides.
worker_interrupt: Any = None


def share_interrupt_with_workers(event: Any) -> None:
    """Remember *event* so that :func:`request_interrupt` reaches worker processes."""
    global worker_interrupt
    worker_interrupt = event


def initialize_worker(event: Any) -> None:
    """Prepare a pool worker process: take interrupts from the parent, not the terminal.

    The handler must be a function.  ``SIG_IGN`` would be inherited by every shell the
    worker starts, and bash cannot undo that.
    """
    share_interrupt_with_workers(event)
    signal.signal(signal.SIGINT, lambda _signum, _frame: None)


def request_interrupt() -> None:
    """Ask every job of this run to stop."""
    interrupt_requested.set()
    if worker_interrupt is not None:
        worker_interrupt.set()


def clear_interrupt() -> None:
    """Forget an earlier request; called when a run starts."""
    interrupt_requested.clear()
    share_interrupt_with_workers(None)


def is_interrupted() -> bool:
    """Return True once the run has been asked to stop."""
    return interrupt_requested.is_set() or (worker_interrupt is not None and worker_interrupt.is_set())
