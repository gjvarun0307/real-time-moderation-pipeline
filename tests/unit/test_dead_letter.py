from types import SimpleNamespace

import pytest

from common.dead_letter import MAX_RAW_CHARS, DeadLetters
from common.metrics import moderation_dead_lettered_total


class FakeDlq:
    def __init__(self, error: Exception | None = None) -> None:
        self.payloads: list[dict] = []
        self._error = error

    async def produce_dlq(self, reason: str, raw_payload: dict) -> None:
        if self._error is not None:
            raise self._error
        self.payloads.append(raw_payload)


def _record(value: bytes | None) -> SimpleNamespace:
    return SimpleNamespace(topic="posts.raw", partition=0, offset=0, value=value)


def _count(error_type: str) -> float:
    return moderation_dead_lettered_total.labels(error_type=error_type)._value.get()


async def test_counter_increments_per_dead_lettered_record():
    dead_letters = DeadLetters(FakeDlq(), "failed")
    before = _count("KeyError")

    await dead_letters.failed(_record(b"a"), KeyError())
    await dead_letters.failed(_record(b"b"), KeyError())

    assert _count("KeyError") == before + 2


async def test_counter_does_not_increment_when_the_dlq_write_fails():
    dead_letters = DeadLetters(FakeDlq(ConnectionError("broker down")), "failed")
    before = _count("KeyError")

    with pytest.raises(ConnectionError):
        await dead_letters.failed(_record(b"a"), KeyError())

    assert _count("KeyError") == before


@pytest.mark.parametrize(
    ("size", "truncated"),
    [(10, False), (MAX_RAW_CHARS, False), (MAX_RAW_CHARS + 1, True), (2_000_000, True)],
)
async def test_raw_is_cut_to_the_limit_and_flagged(size, truncated):
    dlq = FakeDlq()

    await DeadLetters(dlq, "failed").failed(_record(b"x" * size), KeyError())

    assert dlq.payloads[0]["raw"] == "x" * min(size, MAX_RAW_CHARS)
    assert dlq.payloads[0]["raw_truncated"] is truncated


async def test_missing_value_is_not_flagged_as_truncated():
    dlq = FakeDlq()

    await DeadLetters(dlq, "failed").failed(_record(None), KeyError())

    assert dlq.payloads[0]["raw"] is None
    assert dlq.payloads[0]["raw_truncated"] is False
