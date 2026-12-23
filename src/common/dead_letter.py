import structlog
from aiokafka.structs import ConsumerRecord

from common.metrics import moderation_dead_lettered_total
from common.verdict_store import DlqProducer

logger = structlog.get_logger()

MAX_CONSECUTIVE_FAILURES = 10
MAX_RAW_CHARS = 100_000


class TooManyFailures(Exception):
    """Raised when records keep failing, which points at the service and not the input."""


class DeadLetters:
    """Send failed records to the DLQ, giving up when too many fail in a row."""

    def __init__(self, dlq: DlqProducer, event: str) -> None:
        self._dlq = dlq
        self._event = event
        self._consecutive = 0

    def succeeded(self) -> None:
        """Reset the count of failures in a row."""
        self._consecutive = 0

    async def failed(self, record: ConsumerRecord, error: Exception) -> None:
        """Log a record that could not be handled and send it to the DLQ.

        The log line carries the record's position and the error type, never
        its content. A failed DLQ write is raised to the caller. The record
        that reaches the limit of failures in a row is not written; the caller
        gets `TooManyFailures` and must not commit it.
        """
        self._consecutive += 1
        error_type = type(error).__name__
        logger.error(
            self._event,
            topic=record.topic,
            partition=record.partition,
            offset=record.offset,
            error_type=error_type,
            consecutive_failures=self._consecutive,
            exc_info=error,
        )
        if self._consecutive >= MAX_CONSECUTIVE_FAILURES:
            raise TooManyFailures(
                f"{self._consecutive} records failed in a row, last error type {error_type}"
            )

        raw = None if record.value is None else record.value.decode("utf-8", errors="replace")
        await self._dlq.produce_dlq(
            "processing_failed",
            {
                "topic": record.topic,
                "partition": record.partition,
                "offset": record.offset,
                "error_type": error_type,
                "raw": None if raw is None else raw[:MAX_RAW_CHARS],
                "raw_truncated": raw is not None and len(raw) > MAX_RAW_CHARS,
            },
        )
        moderation_dead_lettered_total.labels(error_type=error_type).inc()
