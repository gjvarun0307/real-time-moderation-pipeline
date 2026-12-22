"""Building the final Verdict for an escalated post, with or without an LLM response.
"""

import time

import uuid6

from common.schemas import AdjudicateResponse, EscalateMessage, Verdict


def build_verdict(
    message: EscalateMessage,
    response: AdjudicateResponse,
    *,
    provider: str,
    prompt_version: str,
) -> Verdict:
    decided_time_us = int(time.time() * 1_000_000)
    return Verdict(
        id=str(uuid6.uuid7()),
        post_uri=message.post_uri,
        author_hash=message.author_hash,
        lang_predicted=message.lang_predicted,
        lang_declared=message.lang_declared,
        lang_confidence=message.lang_confidence,
        decision=response.decision,
        resolved_tier=2,
        score_toxic=response.score_toxic,
        score_severe=response.score_severe,
        score_obscene=response.score_obscene,
        score_threat=response.score_threat,
        score_insult=response.score_insult,
        score_identity=response.score_identity,
        low_confidence=False,
        escalation_sampled_out=False,
        # Reuses the upstream Tier 1 model version — Verdict.model_version
        # is required with no LLM-specific alternative field.
        model_version=message.tier1_model_version,
        prompt_version=prompt_version,
        adjudicator_provider=provider,
        source=message.source,
        event_time_us=message.event_time_us,
        decided_time_us=decided_time_us,
        latency_ms=max(0, (decided_time_us - message.event_time_us) // 1000),
    )


def build_fallback_verdict(message: EscalateMessage, tau_mid: float) -> Verdict:
    """Build a low-confidence verdict from the message's Tier 1 scores.

    Blocks when the toxic score is above tau_mid, otherwise allows.
    """
    decided_time_us = int(time.time() * 1_000_000)
    return Verdict(
        id=str(uuid6.uuid7()),
        post_uri=message.post_uri,
        author_hash=message.author_hash,
        lang_predicted=message.lang_predicted,
        lang_declared=message.lang_declared,
        lang_confidence=message.lang_confidence,
        decision="BLOCK" if message.tier1_score_toxic > tau_mid else "ALLOW",
        resolved_tier=1,
        score_toxic=message.tier1_score_toxic,
        score_severe=message.tier1_score_severe,
        score_obscene=message.tier1_score_obscene,
        score_threat=message.tier1_score_threat,
        score_insult=message.tier1_score_insult,
        score_identity=message.tier1_score_identity,
        low_confidence=True,
        escalation_sampled_out=False,
        model_version=message.tier1_model_version,
        prompt_version=None,
        adjudicator_provider=None,
        source=message.source,
        event_time_us=message.event_time_us,
        decided_time_us=decided_time_us,
        latency_ms=max(0, (decided_time_us - message.event_time_us) // 1000),
    )
