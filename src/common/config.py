from pydantic_settings import BaseSettings, SettingsConfigDict


class IngestSettings(BaseSettings):
    """Env-configured settings for ingest-service."""

    model_config = SettingsConfigDict(env_prefix="INGEST_", env_file=".env")

    # Jetstream connection. 
    jetstream_endpoints: list[str] = [
        "wss://jetstream2.us-east.bsky.network/subscribe",
        "wss://jetstream1.us-east.bsky.network/subscribe",
        "wss://jetstream1.us-west.bsky.network/subscribe",
        "wss://jetstream2.us-west.bsky.network/subscribe",
    ]
    wanted_collections: str = "app.bsky.feed.post"

    # Cursor persistence. Redis service name matches
    # infra/k8s/base/redis/service.yaml.
    redis_url: str = "redis://redis:6379/0"
    cursor_redis_key: str = "ingest:cursor"
    cursor_persist_interval_seconds: float = 5.0
    # flagged as assumption, until verified.
    cursor_max_staleness_seconds: int = 3600

    # Reconnect backoff :base 1s, cap 60s, full jitter.
    reconnect_base_delay_seconds: float = 1.0
    reconnect_max_delay_seconds: float = 60.0

    # Sized for replay load, not live traffic — a 20k queue at the live
    # ~40/sec rate is 500s of buffer and will never fill.
    queue_max: int = 20_000

    # Unconditional cap on admission into Redpanda, independent of
    # AdaptiveQueue's own in-process queue pressure (queue_max above
    # rarely gets close to full at these volumes). Applied in
    # AdaptiveQueue.offer as min(floor * lag multiplier, tier_rate), so
    # queue-pressure sampling still tightens further below it if the queue
    # ever does fill.
    ingest_sample_rate_floor: float = 0.02

    # Classifier lag, read to lower the sampling rate while the classifier
    # is behind. Key/TTL must match ClassifierSettings'.
    lag_shedding_enabled: bool = True
    lag_poll_interval_seconds: float = 5.0
    lag_signal_key: str = "classifier:lag"
    lag_signal_ttl_seconds: float = 30.0

    # Redpanda. Service name matches infra/k8s/base/redpanda/service.yaml.
    kafka_bootstrap_servers: str = "redpanda:9092"
    posts_raw_topic: str = "posts.raw"
    dlq_topic: str = "moderation.dlq"

    # No default on purpose — must come from env, never hardcoded.
    author_hash_salt: str

    fasttext_model_path: str | None = None

    # Posts detected as any other language are counted and dropped.
    supported_langs: list[str] = ["en", "es", "it", "tr"]


class ClassifierSettings(BaseSettings):
    """Env-configured settings for classifier-service."""

    model_config = SettingsConfigDict(env_prefix="CLASSIFIER_", env_file=".env")

    # Redpanda. Service name matches infra/k8s/base/redpanda/service.yaml.
    kafka_bootstrap_servers: str = "redpanda:9092"
    posts_raw_topic: str = "posts.raw"
    verdicts_topic: str = "moderation.verdicts"
    escalate_topic: str = "moderation.escalate"
    dlq_topic: str = "moderation.dlq"
    consumer_group: str = "classifier"

    # No default on purpose — must come from env, never hardcoded.
    database_url: str

    # Deterministic on post ID (src.common.determinism), same idea as
    # the budget guard's escalation sampling — reproducible under replay.
    allow_sample_bps: int = 100  # 1% of ALLOW

    # Tier 0 lexicons.
    lexicon_dir: str = "models/lexicons"

    # Tier 1 — model artifact fetched from R2 at startup, not baked into
    # the image, so a new export rolls via config + restart.
    tier1_version_tag: str = "v1-70dee6e"
    tier1_model_cache_dir: str = "/app/models/tier1"
    max_seq_len: int = 192  # ja p99, docs/MEASURED_BASELINE.md
    onnx_intra_op_threads: int = 2  # ~1.5x throughput vs 1 thread, metrics.local.md

    # Routing thresholds. Global defaults; lang_threshold_overrides lets a
    # specific lang_predicted override any of tau_lo/tau_hi/tau_mid once
    # per-language eval data exists.
    tau_lo: float = 0.15
    tau_hi: float = 0.85
    tau_mid: float = 0.5  # midpoint placeholder — spec doesn't pin this value
    lang_threshold_overrides: dict[str, dict[str, float]] = {}

    # Budget guard. Redis service name matches infra/k8s/base/redis/service.yaml.
    redis_url: str = "redis://redis:6379/0"
    budget_key_prefix: str = "classifier:budget"
    # Share of uncertain-band posts escalated, in basis points. To be
    # recalculated from live measurements; the daily cap bounds spend.
    adjudication_sample_bps: int = 87
    # Gemini's 500 requests/day less a 20% margin, see docs/BUDGET.md.
    adjudication_daily_cap: int = 400

    # Overflow flag — written by adjudicator-service when its
    # moderation.escalate consumer lag exceeds a threshold, read here to
    # stop escalating entirely. Values must match AdjudicatorSettings'.
    overflow_flag_key: str = "adjudicator:overflow_active"
    overflow_flag_ttl_seconds: float = 30.0

    # Consumer lag, published for ingest-service. Values must match
    # IngestSettings'.
    lag_signal_key: str = "classifier:lag"
    lag_signal_ttl_seconds: float = 30.0

    # R2 (Cloudflare) — bucket/account/access-key-id are non-secret, see
    # classifier.tier1.download. Only the secret key comes from env.
    # No default on purpose — must come from env, never hardcoded.
    r2_secret_access_key: str


class AdjudicatorSettings(BaseSettings):
    """Env-configured settings for adjudicator-service."""

    model_config = SettingsConfigDict(env_prefix="ADJUDICATOR_", env_file=".env")

    # Redpanda. Service name matches infra/k8s/base/redpanda/service.yaml.
    kafka_bootstrap_servers: str = "redpanda:9092"
    escalate_topic: str = "moderation.escalate"
    verdicts_topic: str = "moderation.verdicts"
    dlq_topic: str = "moderation.dlq"
    consumer_group: str = "adjudicator"

    # No default on purpose — must come from env, never hardcoded.
    database_url: str

    # Share of ALLOW verdicts saved as full rows, in basis points.
    allow_sample_bps: int = 100
    # Tier 1 toxic score above which a post is blocked when no LLM verdict is
    # available. Must match ClassifierSettings.tau_mid.
    tau_mid: float = 0.5
    # Deliberately small — this consumer is deliberately slow (spec §4.3).
    max_poll_records: int = 5

    # Overflow flag. Redis service name matches infra/k8s/base/redis/service.yaml.
    # Key/TTL must match ClassifierSettings' — same flag, two readers/writers.
    redis_url: str = "redis://redis:6379/0"
    overflow_flag_key: str = "adjudicator:overflow_active"
    overflow_flag_ttl_seconds: float = 30.0
    # Unverified starting guess — escalate-topic volume is tiny
    # (~1-2 msgs/hour at the current sample rate), tune once real lag
    # behavior is observed.
    overflow_lag_threshold: int = 200

    prompt_path: str = "prompts/adjudicate_v2.txt"

    # Gemini (main provider). Limits: requests and tokens per minute and per
    # day; None means no published limit. See docs/BUDGET.md.
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/models"
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_rpm: int = 15
    gemini_rpd: int = 500
    gemini_tpm: int = 250_000
    gemini_tpd: int | None = None
    gemini_tokens_per_call: int = 900  # estimate, prompt plus completion
    gemini_timeout_seconds: float = 15.0
    # No default on purpose — must come from env, never hardcoded.
    gemini_api_key: str

    # Groq (backup).
    groq_base_url: str = "https://api.groq.com/openai/v1/chat/completions"
    groq_model: str = "openai/gpt-oss-20b"
    groq_rpm: int = 10
    groq_rpd: int = 100
    groq_tpm: int = 8_000
    groq_tpd: int | None = 200_000
    groq_tokens_per_call: int = 900  # estimate, prompt plus completion
    groq_timeout_seconds: float = 15.0
    # No default on purpose — must come from env, never hardcoded.
    groq_api_key: str

    # Circuit breaker (spec §4.3): 5 failures -> open 30s -> half-open probe.
    circuit_failure_threshold: int = 5
    circuit_open_seconds: float = 30.0

    # Retry (spec §4.3): max 2, exponential backoff + full jitter, never
    # retry 4xx.
    retry_max: int = 2
    retry_base_delay_seconds: float = 1.0
    retry_max_delay_seconds: float = 10.0

    # Cost tracking for adjudicator_cost_usd_total — $0 while under free-tier
    # quota; defaulted to 0.0 until real paid-tier pricing is checked.
    groq_cost_per_1k_prompt_tokens_usd: float = 0.0
    groq_cost_per_1k_completion_tokens_usd: float = 0.0
    gemini_cost_per_1k_prompt_tokens_usd: float = 0.0
    gemini_cost_per_1k_completion_tokens_usd: float = 0.0


class RetentionSettings(BaseSettings):
    """Env-configured settings for the daily retention CronJob.

    Deliberately narrow (just what the retention job touches) rather than
    reusing ClassifierSettings — the retention pod only needs database
    access, not R2/Redis/model config, so it doesn't need those secrets.
    """

    model_config = SettingsConfigDict(env_prefix="CLASSIFIER_", env_file=".env")

    # No default on purpose — must come from env, never hardcoded.
    database_url: str

    verdict_retention_days: int = 7
    replay_retention_days: int = 2
    rollup_retention_days: int = 30
