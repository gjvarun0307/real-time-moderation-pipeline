# VerdictStore itself isn't unit-tested here — it talks to a real
# Postgres connection pool via asyncpg, and there's no live database
# reachable from this machine (same class of limitation as the
# ingest-service Kafka producer before it was deployed). persist_reason()
# is pure and carries the actual selective-persistence decision logic
# from spec §6, so that's what's covered.

import asyncpg

from common.determinism import deterministic_fraction
from common.metrics import (
    classifier_persist_failures_total,
    classifier_persisted_total,
    classifier_rollup_writes_total,
    moderation_verdict_latency_seconds,
    moderation_verdicts_total,
    record_verdict,
)
from common.schemas import Verdict
from common.verdict_store import persist_reason, save_verdict
from ingest.message import hash_post_uri


class FakeStore:
    def __init__(self, fail: bool = False) -> None:
        self.inserted: list[tuple[Verdict, str]] = []
        self.rolled_up: list[Verdict] = []
        self._fail = fail

    async def insert_verdict(self, verdict: Verdict, reason: str) -> None:
        if self._fail:
            raise asyncpg.PostgresError("database is full")
        self.inserted.append((verdict, reason))

    async def upsert_rollup(self, verdict: Verdict) -> None:
        if self._fail:
            raise asyncpg.PostgresError("database is full")
        self.rolled_up.append(verdict)


class FakeDlq:
    def __init__(self) -> None:
        self.dlq: list[tuple[str, object]] = []

    async def produce_dlq(self, reason: str, raw_payload: object) -> None:
        self.dlq.append((reason, raw_payload))


def _verdict(**overrides: object) -> Verdict:
    defaults: dict[str, object] = {
        "id": "01a01982-4c32-7782-9857-43f3fff3a7ec",
        "post_uri": "at://did:plc:abc/app.bsky.feed.post/xyz",
        "author_hash": "a" * 32,
        "lang_predicted": "en",
        "lang_declared": "en",
        "lang_confidence": 0.9,
        "decision": "ALLOW",
        "resolved_tier": 0,
        "model_version": "stub-random-v0",
        "source": "live",
        "event_time_us": 1,
        "decided_time_us": 2,
        "latency_ms": 0,
    }
    defaults.update(overrides)
    return Verdict.model_validate(defaults)


def test_block_is_always_persisted():
    verdict = _verdict(decision="BLOCK")
    assert persist_reason(verdict, allow_sample_bps=0) == "block"


def test_review_is_always_persisted():
    verdict = _verdict(decision="REVIEW")
    assert persist_reason(verdict, allow_sample_bps=0) == "block"


def test_tier2_is_always_persisted_even_if_allow():
    verdict = _verdict(decision="ALLOW", resolved_tier=2)
    assert persist_reason(verdict, allow_sample_bps=0) == "tier2"


def test_low_confidence_is_always_persisted_even_if_allow():
    verdict = _verdict(decision="ALLOW", low_confidence=True)
    assert persist_reason(verdict, allow_sample_bps=0) == "low_conf"


def test_allow_is_persisted_when_sample_bps_is_maxed_out():
    verdict = _verdict(decision="ALLOW")
    assert persist_reason(verdict, allow_sample_bps=10_000) == "sample"


def test_allow_is_never_persisted_when_sample_bps_is_zero():
    verdict = _verdict(decision="ALLOW")
    assert persist_reason(verdict, allow_sample_bps=0) is None


def test_same_post_uri_always_takes_the_same_sampling_path():
    verdict = _verdict(decision="ALLOW", post_uri="at://did:plc:stable/app.bsky.feed.post/1")
    first = persist_reason(verdict, allow_sample_bps=5_000)
    second = persist_reason(verdict, allow_sample_bps=5_000)
    assert first == second


def test_save_sampling_is_independent_of_ingest_sampling():
    uris = [f"at://did:plc:x/app.bsky.feed.post/{i}" for i in range(200_000)]
    admitted = [u for u in uris if deterministic_fraction(u) < 0.02]
    saved = [
        u
        for u in admitted
        if persist_reason(_verdict(post_uri=hash_post_uri(u, "s")), 100) == "sample"
    ]
    assert 0.005 < len(saved) / len(admitted) < 0.015


def test_llm_block_is_saved_as_tier2():
    assert persist_reason(_verdict(decision="BLOCK", resolved_tier=2), 100) == "tier2"


def test_demo_verdict_has_no_persist_reason():
    verdict = _verdict(source="demo", decision="BLOCK", resolved_tier=2, low_confidence=True)
    assert persist_reason(verdict, 10_000) is None


async def test_demo_verdict_is_never_saved():
    store, dlq = FakeStore(), FakeDlq()

    await save_verdict(store, dlq, _verdict(source="demo", decision="BLOCK"), 100)

    assert store.inserted == [] and store.rolled_up == []
    assert dlq.dlq == []


async def test_full_row_is_inserted_and_counted():
    store = FakeStore()
    verdict = _verdict(decision="BLOCK")
    counter = classifier_persisted_total.labels(persist_reason="block")
    before = counter._value.get()

    await save_verdict(store, FakeDlq(), verdict, 0)

    assert store.inserted == [(verdict, "block")]
    assert store.rolled_up == []
    assert counter._value.get() == before + 1


async def test_unsampled_allow_is_rolled_up_and_counted():
    store = FakeStore()
    verdict = _verdict()
    before = classifier_rollup_writes_total._value.get()

    await save_verdict(store, FakeDlq(), verdict, 0)

    assert store.rolled_up == [verdict]
    assert store.inserted == []
    assert classifier_rollup_writes_total._value.get() == before + 1


async def test_failed_write_goes_to_dlq_without_raising():
    dlq = FakeDlq()
    verdict = _verdict(decision="ALLOW", resolved_tier=2)
    counter = classifier_persist_failures_total.labels(persist_reason="tier2")
    before = counter._value.get()

    await save_verdict(FakeStore(fail=True), dlq, verdict, 0)

    assert dlq.dlq == [("persist_failed", verdict.model_dump())]
    assert counter._value.get() == before + 1


def test_record_verdict_counts_and_times_by_label():
    verdict = _verdict(decision="BLOCK", resolved_tier=2, source="demo", latency_ms=45_000)
    count = moderation_verdicts_total.labels(decision="BLOCK", tier="2", lang="en", source="demo")
    latency = moderation_verdict_latency_seconds.labels(tier="2", source="demo")
    count_before, sum_before = count._value.get(), latency._sum.get()

    record_verdict(verdict)

    assert count._value.get() == count_before + 1
    assert latency._sum.get() == sum_before + 45.0


def test_verdict_latency_buckets_reach_one_hour():
    child = moderation_verdict_latency_seconds.labels(tier="1", source="live")
    assert child._upper_bounds == [
        *(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 900, 3600),
        float("inf"),
    ]
