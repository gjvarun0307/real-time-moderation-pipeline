import pytest
import structlog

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
