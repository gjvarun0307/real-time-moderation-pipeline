import asyncio
import json
from collections.abc import AsyncIterator

import pytest
import structlog
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError as RedisConnectionError

from common.config import IngestSettings
from common.logging import configure_logging
from common.metrics import ingest_sample_rate
from common.schemas import PostsRawMessage, RawEvent
from ingest import service as service_module
from ingest.backpressure import AdaptiveQueue
from ingest.dedup import BloomDedup
from ingest.firehose import FirehoseSource
from ingest.message import hash_post_uri
from ingest.service import IngestService


class FakeFirehoseSource(FirehoseSource):
    def __init__(self, events: list[RawEvent]) -> None:
        self._events = events

    async def stream(self) -> AsyncIterator[RawEvent]:
        for event in self._events:
            yield event


class FakeIdentifier:
    def __init__(self, lang: str = "en", confidence: float = 0.9) -> None:
        self.lang = lang
        self.confidence = confidence

    def predict(self, _text: str) -> tuple[str, float]:
        return self.lang, self.confidence


class FakeCursorStore:
    async def close(self) -> None:
        pass


class FakeLagSignal:
    """Returns (or raises) each scripted result in turn."""

    def __init__(self, results: list[object] | None = None) -> None:
        self.results = results or []
        self.reads = 0
        self.closed = False

    async def read(self) -> int | None:
        self.reads += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self) -> None:
        self.closed = True


class FakeProducer:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.dlq_calls: list[tuple[str, object]] = []

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def produce_post(self, message: PostsRawMessage) -> None:
        pass

    async def produce_dlq(self, reason: str, raw_payload: object) -> None:
        self.dlq_calls.append((reason, raw_payload))


def _settings() -> IngestSettings:
    return IngestSettings(author_hash_salt="test-salt")


def _valid_post_event(rkey: str = "xyz", text: str = "hello world") -> RawEvent:
    return RawEvent.model_validate(
        {
            "did": "did:plc:abc123",
            "time_us": 1000,
            "kind": "commit",
            "commit": {
                "rev": "r1",
                "operation": "create",
                "collection": "app.bsky.feed.post",
                "rkey": rkey,
                "cid": "bafy",
                "record": {"text": text, "langs": ["en"]},
            },
        }
    )


def _malformed_commit_event() -> RawEvent:
    return RawEvent.model_validate(
        {
            "did": "did:plc:bad",
            "time_us": 2000,
            "kind": "commit",
            "commit": {"operation": "create"},  # missing required fields
        }
    )


def _identity_event() -> RawEvent:
    return RawEvent.model_validate({"did": "did:plc:x", "time_us": 3000, "kind": "identity"})


def _build_service(
    events: list[RawEvent], identifier: FakeIdentifier | None = None
) -> tuple[IngestService, FakeProducer, "AdaptiveQueue[PostsRawMessage]"]:
    queue: AdaptiveQueue[PostsRawMessage] = AdaptiveQueue(maxsize=100)
    producer = FakeProducer()
    service = IngestService(
        settings=_settings(),
        source=FakeFirehoseSource(events),
        identifier=identifier or FakeIdentifier(),
        dedup=BloomDedup(),
        queue=queue,
        producer=producer,
        cursor_store=FakeCursorStore(),
        lag_signal=FakeLagSignal(),
    )
    return service, producer, queue


async def test_accepted_post_lands_in_queue():
    service, _producer, queue = _build_service([_valid_post_event()])
    await service.run_ingest_loop()
    assert queue.queue.qsize() == 1
    message = queue.queue.get_nowait()
    assert message.text == "hello world"
    assert message.lang_predicted == "en"


async def test_schema_invalid_event_goes_to_dlq_not_queue():
    service, producer, queue = _build_service([_malformed_commit_event()])
    await service.run_ingest_loop()
    assert queue.queue.qsize() == 0
    assert len(producer.dlq_calls) == 1
    assert producer.dlq_calls[0][0] == "schema_invalid"


async def test_non_dlq_rejection_is_silently_dropped():
    service, producer, queue = _build_service([_identity_event()])
    await service.run_ingest_loop()
    assert queue.queue.qsize() == 0
    assert len(producer.dlq_calls) == 0


async def test_duplicate_post_only_enqueued_once():
    event = _valid_post_event(rkey="same-rkey")
    service, _producer, queue = _build_service([event, event])
    await service.run_ingest_loop()
    assert queue.queue.qsize() == 1


async def test_one_bad_event_does_not_stop_the_loop(monkeypatch):
    import ingest.service as service_module

    calls = {"n": 0}
    real_normalize = service_module.normalize

    def flaky_normalize(text: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("simulated unexpected failure")
        return real_normalize(text)

    monkeypatch.setattr(service_module, "normalize", flaky_normalize)

    events = [
        _valid_post_event(rkey="first", text="first"),
        _valid_post_event(rkey="second", text="second"),
    ]
    service, _producer, queue = _build_service(events)
    await service.run_ingest_loop()

    # first event's handling raised and was swallowed; second still processed
    assert queue.queue.qsize() == 1
    assert queue.queue.get_nowait().text == "second"


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.mark.parametrize("lang", ["en", "es", "it", "tr"])
async def test_supported_language_is_queued_and_counted(lang):
    before = _sample("ingest_lang_supported_total", lang=lang)
    service, _producer, queue = _build_service([_valid_post_event()], FakeIdentifier(lang=lang))
    await service.run_ingest_loop()
    assert queue.queue.qsize() == 1
    assert _sample("ingest_lang_supported_total", lang=lang) == before + 1


@pytest.mark.parametrize(("predicted", "label"), [("ja", "ja"), ("", "unknown")])
async def test_unsupported_language_is_skipped_and_counted(predicted, label):
    before = _sample("ingest_lang_skipped_total", lang=label)
    service, _producer, queue = _build_service(
        [_valid_post_event()], FakeIdentifier(lang=predicted)
    )
    await service.run_ingest_loop()
    assert queue.queue.qsize() == 0
    assert _sample("ingest_lang_skipped_total", lang=label) == before + 1


async def test_skipped_post_still_counts_toward_language_disagreement():
    labels = {"declared": "en", "predicted": "ja"}
    before = _sample("ingest_lang_disagreement_total", **labels)
    service, _producer, _queue = _build_service([_valid_post_event()], FakeIdentifier(lang="ja"))
    await service.run_ingest_loop()
    assert _sample("ingest_lang_disagreement_total", **labels) == before + 1


async def test_queue_is_offered_raw_link_while_message_carries_hashed_one(monkeypatch):
    service, _producer, queue = _build_service([_valid_post_event()])
    offered: list[tuple[str, PostsRawMessage]] = []
    monkeypatch.setattr(queue, "offer", lambda key, message: offered.append((key, message)))
    await service.run_ingest_loop()

    raw = "at://did:plc:abc123/app.bsky.feed.post/xyz"
    [(key, message)] = offered
    assert key == raw
    assert message.post_uri == hash_post_uri(raw, "test-salt")


async def test_handler_failure_log_leaks_no_post_data(monkeypatch, capsys):
    import ingest.service as service_module

    def broken_normalize(text: str) -> str:
        raise ValueError(f"cannot normalise {text} from did:plc:abc123")

    monkeypatch.setattr(service_module, "normalize", broken_normalize)
    service, _producer, _queue = _build_service([_valid_post_event(text="private words")])

    configure_logging()
    try:
        await service.run_ingest_loop()
    finally:
        structlog.reset_defaults()

    output = capsys.readouterr().out
    assert "did:" not in output
    assert "private words" not in output
    assert "app.bsky.feed.post" not in output
    entry = json.loads(output)
    assert entry["event"] == "ingest_event_handling_failed"
    assert entry["exception"]["type"] == "ValueError"
    assert "broken_normalize" in [f["function"] for f in entry["exception"]["frames"]]


async def test_run_produce_loop_drains_queue_via_producer():
    queue: AdaptiveQueue[PostsRawMessage] = AdaptiveQueue(maxsize=10)
    producer = FakeProducer()
    sent: list[PostsRawMessage] = []

    async def capture(message: PostsRawMessage) -> None:
        sent.append(message)

    producer.produce_post = capture  # type: ignore[method-assign]

    service = IngestService(
        settings=_settings(),
        source=FakeFirehoseSource([]),
        identifier=FakeIdentifier(),
        dedup=BloomDedup(),
        queue=queue,
        producer=producer,
        cursor_store=FakeCursorStore(),
        lag_signal=FakeLagSignal(),
    )

    msg = PostsRawMessage(
        id="01a01982-4c32-7782-9857-43f3fff3a7ec",
        post_uri="at://did:plc:a/app.bsky.feed.post/1",
        author_hash="a" * 32,
        text="hi",
        text_normalized="hi",
        lang_declared="en",
        lang_declared_raw="en",
        lang_predicted="en",
        lang_confidence=0.9,
        event_time_us=1,
        ingest_time_us=2,
        char_len=2,
        has_emoji=False,
        source="live",
    )
    queue.queue.put_nowait(msg)

    task = asyncio.create_task(service.run_produce_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sent == [msg]


class _StopLoop(Exception):
    pass


async def _poll_lag(monkeypatch, results: list[object]) -> tuple[list[float], list[dict]]:
    """Runs the lag loop over `results`; returns the rate after each poll and the logs."""
    service, _producer, queue = _build_service([])
    queue = AdaptiveQueue(maxsize=100, sample_rate_floor=0.1)
    service._queue = queue
    signal = FakeLagSignal(list(results))
    service._lag_signal = signal
    rates: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        assert seconds == 5.0
        queue.offer("k", "x")  # type: ignore[arg-type]
        rates.append(ingest_sample_rate._value.get())
        if not signal.results:
            raise _StopLoop

    monkeypatch.setattr(service_module.asyncio, "sleep", fake_sleep)
    with structlog.testing.capture_logs() as logs, pytest.raises(_StopLoop):
        await service.run_lag_poll_loop()
    return rates, [e for e in logs if e["event"] == "ingest_lag_multiplier_changed"]


async def test_lag_loop_lowers_the_rate_and_recovers(monkeypatch):
    rates, changes = await _poll_lag(monkeypatch, [5000, 4000, 500, None])
    assert rates == pytest.approx([0.005, 0.005, 0.05, 0.1])
    assert [e["multiplier"] for e in changes] == [0.05, 0.5, 1.0]


async def test_redis_error_keeps_configured_rate(monkeypatch):
    error = RedisConnectionError("unreachable")
    rates, changes = await _poll_lag(monkeypatch, [error, error, 5000, error, 5000])
    assert rates == pytest.approx([0.1, 0.1, 0.005, 0.1, 0.005])
    assert [e["multiplier"] for e in changes] == [0.05, 1.0, 0.05]


async def test_shedding_disabled_ignores_lag():
    service, _producer, queue = _build_service([])
    service._settings = IngestSettings(author_hash_salt="test-salt", lag_shedding_enabled=False)
    signal = FakeLagSignal([5000])
    service._lag_signal = signal

    await asyncio.wait_for(service.run_lag_poll_loop(), timeout=1)

    queue.offer("k", "x")  # type: ignore[arg-type]
    assert signal.reads == 0
    assert ingest_sample_rate._value.get() == 1.0


async def test_stop_closes_the_lag_signal():
    service, _producer, _queue = _build_service([])
    signal = FakeLagSignal()
    service._lag_signal = signal
    await service.stop()
    assert signal.closed
