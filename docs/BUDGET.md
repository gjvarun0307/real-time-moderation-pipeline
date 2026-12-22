# Budget — free-tier capacity math

Done 5 probe runs across different times of day (`docs/MEASURED_BASELINE.md`).
This doc plans capacity with these data.

## 1. Actual measured ingest rate

| Probe run | Usable posts/sec | Projected daily |
|---|---|---|
| 2026-08-11 05:55Z | 37.46 | 3,236,848 |
| 2026-08-11 13:04Z | 42.09 | 3,636,350 |
| 2026-08-11 18:38Z | 31.30 | 2,704,596 |
| 2026-08-11 23:44Z | 44.49 | 3,843,705 |
| 2026-08-13 06:01Z | 39.68 | 3,428,018 |
| **Average** | **39.00 /sec** | **3,369,903 /day** |
| **Range** | 31.30 – 44.49 /sec | 2,704,596 – 3,843,705 /day |


## 2. LLM adjudication budget

The cascade design assumes Tier 0 resolves ~60% (40% reach Tier 1) and 6%
of what reaches Tier 1 lands in the escalation band. **Those percentages
are design targets, not measurements — Tier 0 and Tier 1 don't exist yet,
so there's no real decision mix to measure.** Applying them to our actual
average rate rather than the original single-sample one:

```
3,369,903 posts/day (avg, actual)
  × 40% reaching Tier 1        = 1,347,961/day
  × 6% escalation band          = 80,878/day
```

At the peak observed run (3,843,705/day) that's **92,249/day** in the
escalation band — use this as the sizing ceiling, not the average.

The LLM budget is 400 calls a day (below), so against an ~81k–92k/day
band it is **~200–230× over budget**. A budget guard is therefore
mandatory: it escalates a deterministic sample of the band and stops at a
daily cap.

### Providers and limits

Limits as of **2026-12-22**:

| Role | Provider / model | Requests/min | Requests/day | Tokens/min | Tokens/day |
|---|---|---|---|---|---|
| **Main** | Gemini 3.5 Flash-Lite | 15 | 500 | 250K | no published limit |
| **Backup** | Groq `openai/gpt-oss-20b` | 10 | 100 | 8K | 200K |

- An earlier version of this document sized the budget on Groq at
  1,000 requests/day. **That figure no longer holds**: the limit is 100.
  This is why Gemini is now the main provider.
- Groq's 10 requests/minute comes from a free-tier comparison table, not
  from the account itself.
- **900 tokens per call (prompt plus completion) is an estimate**, still to
  be measured with `scripts/adjudicator_sanity_check.py`.

Both providers are asked for a JSON reply, which is validated against the
schema with one repair attempt.

### Arithmetic

Each budget takes the tighter of the request limit and the token limit,
then keeps a 20% margin. Daily figures round down.

```
Gemini per minute = min(15, 250,000 / 900 = 277) × 0.8 = 12.0 calls
Gemini per day    = 500 × 0.8                          = 400 calls
Groq per minute   = min(10, 8,000 / 900 = 8.89) × 0.8  = 7.11 calls
Groq per day      = min(100, 200,000 / 900 = 222) × 0.8 = 80 calls
```

The adjudicator paces every call, including retries and repairs, at the
per-minute figure.

The daily cap is **400**, from Gemini alone. Groq is used when Gemini
fails or its circuit breaker is open, so it adds no everyday capacity. It
also cannot replace Gemini for a whole day: it covers about 80 calls.

The cap counts escalated posts, not provider calls. Retries and repairs
spend provider quota too, and the 20% margin is the only allowance for
them.

### `ADJUDICATION_SAMPLE_BPS`

`ADJUDICATION_SAMPLE_BPS = 87` was derived from the old 1,000/day figure
and has not been recalculated yet; that waits for live measurements. At
the peak band above it would select ~800 posts a day, so the daily cap of
400 is what enforces the limit. Posts that are not escalated take the Tier
1 verdict flagged `low_confidence=true`. Full escalation
(`sample_bps=10000`) is reserved for bounded load tests, never live
traffic.

## 3. Postgres storage (selective persistence)

A row is persisted only when: `BLOCK`/`REVIEW`, Tier-2-resolved,
`low_confidence`, or the deterministic 1% `ALLOW` sample. The `ALLOW`
sample is the one component computable now, since it doesn't depend on
classifier behavior — it's a flat 1% of whatever fraction of daily volume
ends up `ALLOW`:

| Assumed ALLOW share | Rows/day (1% sample, avg volume) | Rows accumulated over 30d retention | Approx size @ 300B/row |
|---|---|---|---|
| 70% | 23,589 | 707,679 | 212 MB |
| 85% | 28,644 | 859,315 | 258 MB |
| 95% | 32,014 | 960,415 | 288 MB |

So **the `ALLOW` sample alone is likely to consume roughly half the
500 MB steady-state target** within its own 30-day retention window,
*before counting a single `BLOCK`/`REVIEW`/Tier-2/`low_confidence` row*.
The `BLOCK`/`REVIEW`/Tier-2/`low_confidence` share can't be estimated at
all yet — it's `___` until Tier 0/1 exist and there's a real score
distribution to sample from.

**Open question, not yet answered anywhere in this repo:** the retention
cronjob (see `docs/PRIVACY.md`) only deletes rows where `persist_reason =
'sample'` (after 30d) or `source = 'replay'` (after 7d). Rows persisted
because they were `BLOCK`/`REVIEW`/Tier-2-resolved/`low_confidence` have
**no deletion rule at all** — only their `text` column gets nulled at 24h;
the row itself (scores, decision, timestamps) stays forever. Given that,
"<500 MB steady state" is only true if that category's daily volume stays
small relative to the `ALLOW` sample — worth deciding now whether that's
an acceptable gap, or whether those categories need their own retention
window before Phase 3, since retrofitting a retention policy onto rows
you've decided to keep is a harder conversation than deciding it upfront.

## 4. In-process bloom filter (dedup)

Original worked example: ~190k items in a 1h rotating window at 52/sec,
~330 KB at 0.1% false-positive rate. At our actual average rate:

```
39.00/sec × 3,600s = 140,400 items in a rotating 1h window
```

Bloom filter size scales ~linearly with item count at a fixed FP rate, so
scaling the original reference point: `140,400 / 190,000 × 330 KB ≈ 244 KB`.
Confirm this against whatever bloom filter library is actually chosen in
`ingest-service` (parameters depend on the specific implementation) — this
is a sizing estimate, not a substitute for computing `m` and `k` directly
from the library's own formula once that code exists.

## Summary vs. the original single-sample estimate

| Quantity | Original (52.2/sec single sample) | This doc (39.0/sec, 5-run avg) |
|---|---|---|
| Daily posts | 4.5M | 3.37M (range 2.70M–3.84M) |
| Escalation band/day | ~108k | ~81k (avg) / ~92k (peak) |
| Over free LLM quota | 10–100× | ~200–230× |
| Bloom filter window size | ~190k items / 330 KB | ~140k items / ~244 KB |
| `ADJUDICATION_SAMPLE_BPS` | worked example only (~1,100 @ 12k quota) | **87**, not yet recalculated; daily cap **400** from Gemini 3.5 Flash-Lite (500 RPD), Groq `openai/gpt-oss-20b` (100 RPD) as backup |
| Postgres selective persistence | target <500 MB, arithmetic not shown | ALLOW-sample alone ≈ 212–288 MB/30d; block/review/tier2/low-conf share and retention policy still open |
