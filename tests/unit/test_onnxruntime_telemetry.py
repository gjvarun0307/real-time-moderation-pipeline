import os
import re
from pathlib import Path

DOCKERFILE = Path(__file__).parents[2] / "docker" / "classifier.Dockerfile"


def test_telemetry_is_off_in_the_test_process() -> None:
    assert os.environ["ORT_DISABLE_TELEMETRY"] == "1"


def test_telemetry_is_off_in_the_classifier_image() -> None:
    runtime_stage = DOCKERFILE.read_text().split(" AS runtime")[1]
    assert re.search(r"^(ENV)?\s+ORT_DISABLE_TELEMETRY=1( \\)?$", runtime_stage, re.MULTILINE)
