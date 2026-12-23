"""Settings that must be in place before any test imports the code under test."""

import os

# ONNX Runtime reads this on import. Its upload threads can abort the process
# while it exits, failing a run whose tests all passed.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
