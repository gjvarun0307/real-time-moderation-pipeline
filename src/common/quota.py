"""Turning an LLM provider's published limits into a safe request budget."""


def calls_per_minute(rpm: int, tpm: int, tokens_per_call: int, margin: float = 0.8) -> float:
    """Sustained calls per minute that stay inside both the request and the
    token limit, scaled down by margin."""
    return min(rpm, tpm / tokens_per_call) * margin


def calls_per_day(rpd: int, tpd: int | None, tokens_per_call: int, margin: float = 0.8) -> int:
    """Whole calls per day that stay inside both the request and the token
    limit, scaled down by margin. A tpd of None means no daily token limit."""
    limit = rpd if tpd is None else min(rpd, tpd / tokens_per_call)
    return int(limit * margin)
