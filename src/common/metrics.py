"""Every metric the whole pipeline exposes, registered in one place.
"""

from prometheus_client import Counter, Gauge, Histogram

from common.schemas import Verdict

ingest_reconnects_total = Counter(
    "ingest_reconnects_total",
    "Jetstream WebSocket reconnect attempts",
    ["endpoint"],
)

ingest_events_received_total = Counter(
    "ingest_events_received_total",
    "Raw Jetstream frames received, before any filtering",
)

ingest_dropped_total = Counter(
    "ingest_dropped_total",
    "Events excluded before reaching the bounded queue",
    ["reason"],
)

ingest_lang_disagreement_total = Counter(
    "ingest_lang_disagreement_total",
    "Declared language tag disagrees with fastText's prediction",
    ["declared", "predicted"],
)

ingest_lang_skipped_total = Counter(
    "ingest_lang_skipped_total",
    "Posts dropped because the detected language is unsupported",
    ["lang"],
)

ingest_lang_supported_total = Counter(
    "ingest_lang_supported_total",
    "Posts in a supported language, counted before sampling",
    ["lang"],
)

ingest_duplicates_total = Counter(
    "ingest_duplicates_total",
    "Events dropped as duplicates of a recently seen post",
)

ingest_sample_rate = Gauge(
    "ingest_sample_rate",
    "Current adaptive-sampling admission rate",
)

ingest_queue_depth = Gauge(
    "ingest_queue_depth",
    "Current bounded-queue depth",
)

classifier_verdicts_total = Counter(
    "classifier_verdicts_total",
    "Verdicts produced, by decision",
    ["decision"],
)

classifier_persisted_total = Counter(
    "classifier_persisted_total",
    "Verdicts written as a full Postgres row, by persist reason",
    ["persist_reason"],
)

classifier_rollup_writes_total = Counter(
    "classifier_rollup_writes_total",
    "Verdicts folded into a 1-minute rollup counter instead of a full row",
)

classifier_persist_failures_total = Counter(
    "classifier_persist_failures_total",
    "Verdicts that failed to write to Postgres and were routed to the DLQ, by persist reason",
    ["persist_reason"],
)

classifier_verdict_latency_seconds = Histogram(
    "classifier_verdict_latency_seconds",
    "Time from event_time to decided_time",
)

classifier_consumer_lag = Gauge(
    "classifier_consumer_lag",
    "Summed lag across assigned posts.raw partitions",
)

classifier_tier0_resolved_total = Counter(
    "classifier_tier0_resolved_total",
    "Tier 0 resolutions, by decision and dominant script",
    ["decision", "script"],
)

classifier_tier1_inference_seconds = Histogram(
    "classifier_tier1_inference_seconds",
    "Tier 1 ONNX single-item inference wall time",
)

classifier_tier1_batch_size = Histogram(
    "classifier_tier1_batch_size",
    "Items per Tier 1 inference call",
    buckets=(1, 2, 4, 8, 16, 32),
)

classifier_tier1_seq_len = Histogram(
    "classifier_tier1_seq_len",
    "Tokenized sequence length actually fed to Tier 1",
    buckets=(16, 32, 64, 96, 128, 160, 192),
)

classifier_escalated_total = Counter(
    "classifier_escalated_total",
    "Posts actually produced to moderation.escalate, by language",
    ["lang"],
)

classifier_escalation_sampled_out_total = Counter(
    "classifier_escalation_sampled_out_total",
    "Uncertain-band posts resolved locally instead of escalated, by language",
    ["lang"],
)

classifier_score = Histogram(
    "classifier_score",
    "Calibrated Tier 1 toxic probability",
    buckets=(0.05, 0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95, 1.0),
)

adjudicator_budget_exhausted_total = Counter(
    "adjudicator_budget_exhausted_total",
    "Times the daily escalation budget was already spent when the guard was consulted",
)

classifier_escalation_overflow_skipped_total = Counter(
    "classifier_escalation_overflow_skipped_total",
    "Uncertain-band posts resolved locally because the overflow flag was active, by language",
    ["lang"],
)

classifier_budget_unavailable_total = Counter(
    "classifier_budget_unavailable_total",
    "Uncertain-band posts resolved locally because the quota could not be checked, by language",
    ["lang"],
)

adjudicator_requests_total = Counter(
    "adjudicator_requests_total",
    "Adjudication requests, by provider and outcome",
    ["provider", "outcome"],
)

adjudicator_latency_seconds = Histogram(
    "adjudicator_latency_seconds",
    "Provider call wall time",
    ["provider"],
)

adjudicator_rate_limited_total = Counter(
    "adjudicator_rate_limited_total",
    "429 responses received, by provider",
    ["provider"],
)

adjudicator_circuit_state = Gauge(
    "adjudicator_circuit_state",
    "Circuit breaker state per provider (0=closed, 1=open, 2=half-open)",
    ["provider"],
)

adjudicator_daily_budget_used_ratio = Gauge(
    "adjudicator_daily_budget_used_ratio",
    "Fraction of the daily escalation budget consumed so far today",
)

adjudicator_cost_usd_total = Counter(
    "adjudicator_cost_usd_total",
    "Estimated adjudication cost in USD, by provider",
    ["provider"],
)

adjudicator_overflow_active = Gauge(
    "adjudicator_overflow_active",
    "Whether the escalate-topic overflow flag is currently active (0/1)",
)

adjudicator_consumer_lag = Gauge(
    "adjudicator_consumer_lag",
    "Summed lag across assigned moderation.escalate partitions",
)

adjudicator_dlq_total = Counter(
    "adjudicator_dlq_total",
    "Messages produced to moderation.dlq, by reason",
    ["reason"],
)

adjudicator_validation_repair_total = Counter(
    "adjudicator_validation_repair_total",
    "Structured-output repair attempts, by outcome",
    ["outcome"],
)

moderation_verdicts_total = Counter(
    "moderation_verdicts_total",
    "Verdicts produced, by decision, tier, language and source",
    ["decision", "tier", "lang", "source"],
)

moderation_verdict_latency_seconds = Histogram(
    "moderation_verdict_latency_seconds",
    "Time from event_time to decided_time, by tier and source",
    ["tier", "source"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 900, 3600),
)

postgres_database_bytes = Gauge(
    "postgres_database_bytes",
    "Size of the Postgres database",
)


def record_verdict(verdict: Verdict) -> None:
    """Count one verdict and observe its latency."""
    tier = str(verdict.resolved_tier)
    moderation_verdicts_total.labels(
        decision=verdict.decision, tier=tier, lang=verdict.lang_predicted, source=verdict.source
    ).inc()
    moderation_verdict_latency_seconds.labels(tier=tier, source=verdict.source).observe(
        verdict.latency_ms / 1000
    )


moderation_dead_lettered_total = Counter(
    "moderation_dead_lettered_total",
    "Records written to the DLQ because handling them failed, by error type",
    ["error_type"],
)
