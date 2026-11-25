"""ИИ-конвейер (ARCHITECTURE 2). На этапе 1 — каркас процесса: БД, лог, корректная остановка."""

import logging
import signal
import threading

from core.config import setup_logging
from core.db import get_settings, init_db, session

log = logging.getLogger("worker")
SETTINGS_RELOAD_SEC = 3  # ARCHITECTURE 2.1, п. 9

_stop = threading.Event()


def _handle_stop(signum, _frame) -> None:
    log.info("worker: получен сигнал %s, остановка", signum)
    _stop.set()


def main() -> None:
    setup_logging()
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    init_db()
    log.info("worker started")
    while not _stop.is_set():
        with session() as s:
            get_settings(s)
        _stop.wait(SETTINGS_RELOAD_SEC)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
