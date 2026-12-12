"""Opt-in check that the configured fallback model exists on this host.

Enable with ``SKILLKIT_MODEL_TESTS=1``. It asks the real ``opencode`` CLI
for its model catalog (with a synthetic HOME, exactly as the runner does)
and verifies the configured fallback model is listed, so a stale model name
in ``skillkit.evals.runner.types`` fails the check instead of surfacing as a
failed eval run. It never starts an eval or calls a model.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

import pytest

from skillkit.evals.runner.model_selection import host_for_model
from skillkit.evals.runner.types import FALLBACK_MODEL, LOCAL_MODEL

pytestmark = pytest.mark.skipif(
    os.environ.get("SKILLKIT_MODEL_TESTS") != "1",
    reason="set SKILLKIT_MODEL_TESTS=1 to run live model-availability tests",
)


def opencode_models() -> tuple[str, ...]:
    """Return the model IDs the installed opencode CLI advertises."""
    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run(
            ["opencode", "models", "--standalone"],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env={"PATH": os.environ.get("PATH", os.defpath), "HOME": tmp, "XDG_DATA_HOME": tmp},
        )
    assert result.returncode == 0, f"opencode models failed: {result.stderr.strip()}"
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


@pytest.mark.parametrize("model", [FALLBACK_MODEL])
def test_configured_fallback_model_is_available(model: str) -> None:
    if shutil.which("opencode") is None:
        pytest.skip("the opencode CLI is not installed")
    models = opencode_models()
    assert model in models, (
        f"configured fallback model {model!r} is not in the opencode catalog; "
        "update FALLBACK_MODEL in skillkit.evals.runner.types"
    )


def test_fallback_model_has_a_known_host_label() -> None:
    assert host_for_model(FALLBACK_MODEL) == "opencode/console"


def test_local_model_is_not_mistaken_for_a_fallback() -> None:
    provider, _, name = FALLBACK_MODEL.partition("/")
    assert provider in {"opencode", "opencode-go"}
    assert name
    assert LOCAL_MODEL.partition("/")[0] == "llama-router"
