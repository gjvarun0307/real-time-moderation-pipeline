#!/usr/bin/env python3
"""
Manual check of the provider adapters against the real APIs: measures
tokens per call on varied posts and prints the request budget they allow.

Makes 10 real calls per provider, paced within its per-minute limit.

Usage:

    export GEMINI_API_KEY=...
    export GROQ_API_KEY=...
    python scripts/adjudicator_sanity_check.py
    python scripts/adjudicator_sanity_check.py --provider groq
"""

import argparse
import asyncio
import math
import os
import sys
import time
from pathlib import Path

import aiohttp

sys.path.insert(0, "src")

from adjudicator.prompt import PromptBuilder  # noqa: E402
from adjudicator.providers.base import (  # noqa: E402
    AdjudicationProvider,
    ProviderBadResponse,
)
from adjudicator.providers.gemini import GeminiProvider  # noqa: E402
from adjudicator.providers.groq import GroqProvider  # noqa: E402
from common.config import AdjudicatorSettings  # noqa: E402
from common.quota import calls_per_day, calls_per_minute  # noqa: E402
from common.schemas import AdjudicateResponse, EscalateMessage  # noqa: E402

_PROVIDERS = {"gemini": GeminiProvider, "groq": GroqProvider}

_POSTS = [
    ("en", "I disagree with your take but you make a fair point."),
    ("en", "That referee was useless tonight, what a waste of ninety minutes."),
    (
        "en",
        "Spent the whole weekend repainting the kitchen and now I can't decide if I like "
        "the colour. It looked warm on the sample card, but on the wall it is closer to a "
        "sad biscuit. Opinions welcome before I buy another two tins.",
    ),
    ("es", "No estoy de acuerdo contigo, pero entiendo lo que quieres decir."),
    ("es", "Qué pesado eres con el mismo tema todos los días, cambia ya."),
    ("es", "Hoy he probado la receta de mi abuela y me ha quedado fatal, pero nos reímos mucho."),
    ("it", "Questo film era noiosissimo, ho dormito per metà del tempo."),
    ("it", "Ma davvero pensi che sia una buona idea? A me sembra proprio di no."),
    ("tr", "Bu maçtaki hakem kararları gerçekten çok kötüydü, sinirlerim bozuldu."),
    ("tr", "Yeni telefonun kamerası beklediğim kadar iyi değil, biraz hayal kırıklığı."),
]


def _message(index: int, lang: str, text: str) -> EscalateMessage:
    now_us = int(time.time() * 1_000_000)
    return EscalateMessage(
        id=f"sanity-check-{index}",
        post_uri=f"at://did:plc:sanity/app.bsky.feed.post/{index}",
        author_hash="a" * 32,
        text=text,
        text_normalized=text,
        lang_predicted=lang,
        lang_declared=lang,
        lang_confidence=0.9,
        tier1_score_toxic=0.5,
        tier1_model_version="tier1-onnx-sanity-check",
        source="live",
        event_time_us=now_us,
        escalated_time_us=now_us,
    )


def _percentile_90(values: list[int]) -> int:
    """Nearest-rank 90th percentile."""
    return sorted(values)[math.ceil(len(values) * 0.9) - 1]


async def _measure(
    name: str,
    provider: AdjudicationProvider,
    settings: AdjudicatorSettings,
    builder: PromptBuilder,
    api_key: str,
) -> bool:
    """Calls one provider with every post and prints what it measured.
    Returns False if no call succeeded."""
    rpm = getattr(settings, f"{name}_rpm")
    rpd = getattr(settings, f"{name}_rpd")
    tpm = getattr(settings, f"{name}_tpm")
    tpd = getattr(settings, f"{name}_tpd")
    estimate = getattr(settings, f"{name}_tokens_per_call")
    totals: list[int] = []
    pause = 0.0
    bad_replies = 0
    other_errors = 0

    print(f"\n--- {name}: {len(_POSTS)} posts ---")
    for index, (lang, text) in enumerate(_POSTS, start=1):
        await asyncio.sleep(pause)
        tokens = estimate
        try:
            result = await provider.complete(
                prompt=builder.build(_message(index, lang, text)),
                timeout=getattr(settings, f"{name}_timeout_seconds"),
            )
        except ProviderBadResponse as exc:
            bad_replies += 1
            print(f"{index:>2} {lang} BLOCKED OR MALFORMED: {exc}")
        except Exception as exc:
            other_errors += 1
            detail = str(exc).replace(api_key, "***")
            print(f"{index:>2} {lang} FAILED {type(exc).__name__}: {detail}")
        else:
            usage = result.usage
            total = usage.prompt_tokens + usage.completion_tokens
            totals.append(total)
            tokens = max(estimate, total)
            try:
                reply = AdjudicateResponse.model_validate_json(result.raw_text).decision
            except ValueError:
                reply = "INVALID REPLY"
            print(
                f"{index:>2} {lang} prompt={usage.prompt_tokens} "
                f"completion={usage.completion_tokens} total={total} {reply}"
            )
        # Paced on the larger of the estimate and what the call really used,
        # so a low estimate does not overrun the token limit.
        pause = 60 / calls_per_minute(rpm, tpm, tokens)

    print(
        f"{name}: {len(totals)}/{len(_POSTS)} calls succeeded, "
        f"{bad_replies} blocked or malformed, {other_errors} other errors"
    )
    if not totals:
        return False
    if (p90 := _percentile_90(totals)) == 0:
        print(f"{name}: no token counts measured")
        return True
    print(f"  {name}_tokens_per_call (90th percentile of total) = {p90}")
    print(f"  calls_per_minute = {calls_per_minute(rpm, tpm, p90):.2f}")
    print(f"  calls_per_day    = {calls_per_day(rpd, tpd, p90)}")
    return True


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=[*_PROVIDERS, "all"], default="all")
    choice = parser.parse_args().provider
    names = list(_PROVIDERS) if choice == "all" else [choice]

    keys = {name: os.environ[f"{name.upper()}_API_KEY"] for name in names}
    # Defaults only: this needs no database URL and reads no env file.
    settings = AdjudicatorSettings.model_construct()
    builder = PromptBuilder(Path(settings.prompt_path))

    failed: list[str] = []
    async with aiohttp.ClientSession() as session:
        for name in names:
            provider = _PROVIDERS[name](
                session,
                api_key=keys[name],
                model=getattr(settings, f"{name}_model"),
                base_url=getattr(settings, f"{name}_base_url"),
            )
            if not await _measure(name, provider, settings, builder, keys[name]):
                failed.append(name)

    if failed:
        sys.exit(f"every call failed for: {', '.join(failed)}")


if __name__ == "__main__":
    asyncio.run(main())
