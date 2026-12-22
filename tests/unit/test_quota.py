import pytest

from common.config import AdjudicatorSettings, ClassifierSettings
from common.quota import calls_per_day, calls_per_minute


def test_tightest_limit_wins():
    assert calls_per_minute(30, 8_000, 900) == pytest.approx(7.11, abs=0.01)
    assert calls_per_day(1_000, 200_000, 900) == 177
    assert calls_per_day(1_000, 10_000_000, 900) == 800


def test_request_limit_wins_per_minute_when_tokens_are_plentiful():
    assert calls_per_minute(15, 250_000, 900) == pytest.approx(12.0)


def test_missing_daily_token_limit_is_ignored():
    assert calls_per_day(500, None, 900) == 400


def test_classifier_daily_cap_matches_the_main_providers_limits():
    main = AdjudicatorSettings.model_construct()

    cap = ClassifierSettings.model_fields["adjudication_daily_cap"].default

    assert cap == calls_per_day(main.gemini_rpd, main.gemini_tpd, main.gemini_tokens_per_call)
    assert cap == 400
