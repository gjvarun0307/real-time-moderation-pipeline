import time
from types import SimpleNamespace

import pytest
import structlog
from redis.exceptions import ConnectionError as RedisConnectionError

import ingest.firehose as firehose_module
from common.config import IngestSettings
from ingest.firehose import JetstreamSource, compute_backoff


def test_compute_backoff_stays_within_bounds():
    for attempt in range(10):
        delay = compute_backoff(attempt, base=1.0, cap=60.0)
        assert 0 <= delay <= 60.0


def test_compute_backoff_respects_cap_even_at_high_attempt_counts():
    delay = compute_backoff(attempt=20, base=1.0, cap=60.0)
    assert delay <= 60.0


def test_compute_backoff_first_attempt_bounded_by_base():
    # attempt=0 -> min(cap, base * 2**0) == base
    delay = compute_backoff(attempt=0, base=1.0, cap=60.0)
    assert 0 <= delay <= 1.0


class _FakeSocket:
    def __init__(self, frames: list[str]) -> None:
        self._frames = frames

    async def __aenter__(self) -> "_FakeSocket":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        pass

    async def __aiter__(self):
        for frame in self._frames:
            yield frame


class _EmptyCursorStore:
    async def load(self) -> None:
        return None


@pytest.mark.parametrize(
    ("frame", "error"),
    [
        ('{"did": "did:plc:abc123", "kind": "private words"}', "ValidationError"),
        ('{"did": "did:plc:abc123", "text": "private words"', "JSONDecodeError"),
    ],
)
async def test_malformed_frame_log_contains_no_frame_content(monkeypatch, frame, error):
    valid = '{"did": "did:plc:ok", "time_us": 1, "kind": "identity"}'
    monkeypatch.setattr(
        firehose_module.websockets, "connect", lambda _url: _FakeSocket([frame, valid])
    )
    source = JetstreamSource(IngestSettings(author_hash_salt="test-salt"), _EmptyCursorStore())

    with structlog.testing.capture_logs() as logs:
        stream = source.stream()
        await anext(stream)
        await stream.aclose()

    [warning] = [e for e in logs if e["event"] == "jetstream_malformed_frame"]
    assert warning["error"] == error
    assert "did:" not in str(warning)
    assert "private words" not in str(warning)


class _FailingCursorStore:
    def __init__(self) -> None:
        self.persist_calls: list[int] = []

    async def load(self) -> None:
        raise RedisConnectionError("unreachable")

    async def persist(self, cursor_us: int) -> None:
        self.persist_calls.append(cursor_us)
        raise RedisConnectionError("unreachable")


def _frames(*times: int) -> list[str]:
    return [f'{{"did": "did:plc:ok", "time_us": {t}, "kind": "identity"}}' for t in times]


async def test_redis_outage_starts_live_and_keeps_streaming(monkeypatch):
    urls: list[str] = []

    def connect(url: str) -> _FakeSocket:
        urls.append(url)
        return _FakeSocket(_frames(1, 2, 3))

    monkeypatch.setattr(firehose_module.websockets, "connect", connect)
    store = _FailingCursorStore()
    settings = IngestSettings(author_hash_salt="test-salt", cursor_persist_interval_seconds=0)
    source = JetstreamSource(settings, store)

    with structlog.testing.capture_logs() as logs:
        stream = source.stream()
        seen = [(await anext(stream)).time_us for _ in range(3)]
        await stream.aclose()

    assert seen == [1, 2, 3]
    assert len(urls) == 1  # no reconnect
    assert "cursor=" not in urls[0]
    assert store.persist_calls == [1, 2, 3]
    events = [e["event"] for e in logs if e["log_level"] == "warning"]
    assert events == ["cursor_load_failed"] + ["cursor_persist_failed"] * 3


async def test_failed_persist_waits_for_the_next_interval(monkeypatch):
    clock = iter([0.0, 6.0, 7.0, 12.0])
    fake_time = SimpleNamespace(monotonic=lambda: next(clock), time=lambda: 0.0)
    monkeypatch.setattr(firehose_module, "time", fake_time)
    monkeypatch.setattr(
        firehose_module.websockets, "connect", lambda _url: _FakeSocket(_frames(1, 2, 3))
    )
    store = _FailingCursorStore()
    source = JetstreamSource(IngestSettings(author_hash_salt="test-salt"), store)

    stream = source.stream()
    for _ in range(3):
        await anext(stream)
    await stream.aclose()

    assert store.persist_calls == [1, 3]


class _DroppingSocket(_FakeSocket):
    async def __aiter__(self):
        for frame in self._frames:
            yield frame
        raise OSError("connection lost")


async def _reconnect_urls(monkeypatch, first_time_us: int) -> tuple[list[str], _FailingCursorStore]:
    """Streams across one dropped connection with the cursor store down."""
    sockets = [_DroppingSocket(_frames(first_time_us)), _FakeSocket(_frames(first_time_us + 1))]
    urls: list[str] = []

    def connect(url: str) -> _FakeSocket:
        urls.append(url)
        return sockets.pop(0)

    monkeypatch.setattr(firehose_module.websockets, "connect", connect)
    store = _FailingCursorStore()
    settings = IngestSettings(author_hash_salt="test-salt", reconnect_base_delay_seconds=0)
    stream = JetstreamSource(settings, store).stream()
    seen = [(await anext(stream)).time_us for _ in range(2)]
    await stream.aclose()

    assert seen == [first_time_us, first_time_us + 1]
    return urls, store


async def test_failed_persist_on_disconnect_still_reconnects(monkeypatch):
    now_us = int(time.time() * 1_000_000)
    urls, store = await _reconnect_urls(monkeypatch, now_us)

    assert store.persist_calls == [now_us]
    assert "cursor=" not in urls[0]
    assert urls[1].endswith(f"&cursor={now_us}")


async def test_stale_in_memory_cursor_is_clamped(monkeypatch):
    fake_time = SimpleNamespace(monotonic=lambda: 0.0, time=lambda: 10_000.0)
    monkeypatch.setattr(firehose_module, "time", fake_time)

    urls, _store = await _reconnect_urls(monkeypatch, 1_000_000)

    assert urls[1].endswith(f"&cursor={(10_000 - 3600) * 1_000_000}")
