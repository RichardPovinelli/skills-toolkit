"""Local-first model selection for the eval runner."""

import io
import json
import urllib.request
from typing import cast

import pytest
from model_constants import FALLBACK_MODEL_REF, FREE_HOSTED_MODEL_REF, LOCAL_MODEL_REF, LOCAL_NAME

from skillkit.evals.runner import model_selection


def test_resolve_model_uses_local_when_probe_lists_it():
    choice = model_selection.resolve_model(probe=lambda: (LOCAL_NAME,))

    assert choice.model == LOCAL_MODEL_REF
    assert choice.reason == "local-available"


def test_resolve_model_falls_back_when_probe_is_unreachable():
    choice = model_selection.resolve_model(probe=lambda: None)

    assert choice.model == FALLBACK_MODEL_REF
    assert choice.reason == "local-unreachable"


def test_resolve_model_falls_back_when_local_model_is_missing():
    choice = model_selection.resolve_model(probe=lambda: ("another-model",))

    assert choice.model == FALLBACK_MODEL_REF
    assert choice.reason == "local-model-missing"


def test_resolve_model_uses_explicit_request_without_probing():
    def forbidden_probe():
        raise AssertionError("explicit model must not probe the local router")

    choice = model_selection.resolve_model(requested=FALLBACK_MODEL_REF, probe=forbidden_probe)

    assert choice.model == FALLBACK_MODEL_REF
    assert choice.reason == "explicit"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FakeOpener:
    def __init__(self, payload=None, error=None, raw=None):
        self.payload = payload
        self.error = error
        self.raw = raw
        self.request: urllib.request.Request | None = None

    def open(self, request, timeout=None):
        self.request = request
        self.timeout = timeout
        if self.error is not None:
            raise self.error
        body = self.raw if self.raw is not None else json.dumps(self.payload).encode("utf-8")
        return FakeResponse(body)


def test_probe_local_models_returns_ids_from_models_endpoint():
    opener = FakeOpener({"data": [{"id": LOCAL_NAME}, {"id": "other"}]})

    models = model_selection.probe_local_models(opener=cast(urllib.request.OpenerDirector, opener))

    assert models == (LOCAL_NAME, "other")
    assert opener.request is not None
    assert opener.request.full_url == "http://host.docker.internal:1235/v1/models"
    assert opener.timeout == 1.5


@pytest.mark.parametrize(
    "opener",
    [
        FakeOpener(error=OSError("connection refused")),
        FakeOpener(raw=b"not json"),
        FakeOpener(payload=None),
        FakeOpener(payload={"data": "not-a-list"}),
    ],
)
def test_probe_local_models_returns_none_for_unusable_responses(opener):
    assert model_selection.probe_local_models(opener=cast(urllib.request.OpenerDirector, opener)) is None


def test_resolve_model_uses_the_default_probe(monkeypatch):
    monkeypatch.setattr(model_selection, "probe_local_models", lambda: (LOCAL_NAME,))

    choice = model_selection.resolve_model()

    assert choice.model == LOCAL_MODEL_REF
    assert choice.reason == "local-available"


def test_host_for_model_labels_local_and_hosted_runs():
    assert model_selection.host_for_model(LOCAL_MODEL_REF) == "opencode/local-router"
    assert model_selection.host_for_model(FALLBACK_MODEL_REF) == "opencode/console"
    assert model_selection.host_for_model(FREE_HOSTED_MODEL_REF) == "opencode/console"
