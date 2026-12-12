"""Shared test fixtures for the eval runner suite."""

import pytest
from model_constants import LOCAL_MODEL_REF

from skillkit.evals.runner import __main__ as runner_main
from skillkit.evals.runner.model_selection import ModelChoice

LOCAL_CHOICE = ModelChoice(
    model=LOCAL_MODEL_REF,
    requested=LOCAL_MODEL_REF,
    reason="local-available",
)


@pytest.fixture
def local_model_choice(monkeypatch):
    """Keep CLI tests hermetic: resolve local without probing or credentials."""
    monkeypatch.setattr(
        runner_main.model_selection,
        "resolve_model",
        lambda **kwargs: LOCAL_CHOICE,
    )
    return LOCAL_CHOICE
