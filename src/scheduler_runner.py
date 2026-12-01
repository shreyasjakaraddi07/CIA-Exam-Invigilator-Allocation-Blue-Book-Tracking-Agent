"""Continuous background scheduler enforcing 2-hour confirmation & late blue book rules."""

from __future__ import annotations

import logging
import time
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler

from src.config import get_settings
from src.services import InvigilationService

logger = logging.getLogger("invigilation_scheduler")


def run_monitoring_cycle(service: InvigilationService | None = None) -> dict[str, Any]:
    """Execute one cycle of confirmation (2h rule) and late blue book (2h post-exam rule) checks."""
    svc = service or InvigilationService()
    conf_res = svc.check_confirmation()
    late_res = svc.check_late_blue_books()
    result = {"confirmation_check": conf_res, "late_blue_book_check": late_res}
    logger.info("Monitoring cycle completed: %s", result)
    return result


class MonitoringScheduler:
    """Thread-safe wrapper around APScheduler BackgroundScheduler."""

    def __init__(self, interval_seconds: int | None = None):
        cfg = get_settings()
        self.interval_seconds = interval_seconds or cfg.scheduler_interval_seconds
        self._scheduler = BackgroundScheduler(timezone=cfg.tz)
        self.last_run_result: dict[str, Any] | None = None
        self.running = False

    def _job(self) -> None:
        try:
            self.last_run_result = run_monitoring_cycle()
        except Exception as exc:
            logger.exception("Scheduler cycle error: %s", exc)
            self.last_run_result = {"error": str(exc)}

    def start(self) -> None:
        if self.running:
            return
        self._scheduler.add_job(
            self._job,
            "interval",
            seconds=self.interval_seconds,
            id="cia_monitoring_job",
            replace_existing=True,
        )
        self._scheduler.start()
        self.running = True

    def stop(self) -> None:
        if self.running:
            self._scheduler.shutdown(wait=False)
            self.running = False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    sched = MonitoringScheduler()
    sched.start()
    logger.info("Scheduler running continuously (interval=%ss). Press Ctrl+C to stop.", sched.interval_seconds)
    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        sched.stop()
        logger.info("Scheduler stopped.")
