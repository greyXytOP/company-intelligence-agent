"""Retry with exponential backoff and jitter."""

import random
import time
from collections.abc import Callable

from app.utils.logger import get_logger

log = get_logger(__name__)


class RetryableError(Exception):
    """A temporary failure. retry_after is the wait in seconds requested by the remote service."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def with_retry[T](
    call: Callable[[], T],
    *,
    attempts: int = 4,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    retry_on: tuple[type[Exception], ...] = (RetryableError,),
    should_retry: Callable[[Exception], bool] = lambda _exc: True,
    sleep: Callable[[float], None] = time.sleep,
    label: str = "operation",
) -> T:
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except retry_on as exc:
            if attempt == attempts or not should_retry(exc):
                raise
            backoff = base_delay * 2 ** (attempt - 1) + random.uniform(0, 1)  # noqa: S311
            delay = min(max(backoff, getattr(exc, "retry_after", None) or 0), max_delay)
            log.warning("%s failed (attempt %d of %d), retrying in %.1fs: %s",
                        label, attempt, attempts, delay, exc)
            sleep(delay)
    raise AssertionError("unreachable")
