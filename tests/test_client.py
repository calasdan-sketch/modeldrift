"""HTTP client against a real local OpenAI-compatible server."""

import os

import pytest

from helpers import FakeOpenAIServer
from modeldrift.client import (
    EndpointError,
    OpenAIClient,
    is_local_endpoint,
    resolve_api_key,
    run_probes,
)


def test_complete_returns_content_and_posts_params():
    with FakeOpenAIServer() as server:
        server.outputs["hello"] = "world"
        client = OpenAIClient(server.endpoint)
        assert client.complete("fake-model", "hello", 0, 64) == "world"
        req = server.requests[0]
        assert req["body"]["model"] == "fake-model"
        assert req["body"]["messages"] == [{"role": "user", "content": "hello"}]
        assert req["body"]["temperature"] == 0
        assert req["body"]["max_tokens"] == 64
        assert req["auth"] is None  # keyless local endpoint


def test_auth_header_sent_when_key_given():
    with FakeOpenAIServer() as server:
        client = OpenAIClient(server.endpoint, api_key="sk-test")
        client.complete("m", "hello", 0, 10)
        assert server.requests[0]["auth"] == "Bearer sk-test"


def test_http_error_is_endpoint_error():
    with FakeOpenAIServer() as server:
        server.error_prompts.add("boom-prompt")
        client = OpenAIClient(server.endpoint)
        with pytest.raises(EndpointError, match="HTTP 500"):
            client.complete("m", "boom-prompt", 0, 10)


def test_malformed_and_empty_responses_are_errors():
    with FakeOpenAIServer() as server:
        server.malformed = True
        client = OpenAIClient(server.endpoint)
        with pytest.raises(EndpointError, match="non-JSON"):
            client.complete("m", "hello", 0, 10)
    with FakeOpenAIServer() as server:
        server.outputs["x"] = ""
        client = OpenAIClient(server.endpoint)
        with pytest.raises(EndpointError, match="empty content"):
            client.complete("m", "x", 0, 10)


def test_unreachable_endpoint_is_error():
    client = OpenAIClient("http://127.0.0.1:1/v1", timeout=2)
    with pytest.raises(EndpointError, match="cannot reach"):
        client.complete("m", "hello", 0, 10)


def test_key_resolution_rules(monkeypatch):
    monkeypatch.setenv("MY_KEY_ENV", "sk-abc")
    assert resolve_api_key("https://api.example.com/v1", "MY_KEY_ENV") == "sk-abc"
    monkeypatch.delenv("MY_KEY_ENV")
    assert resolve_api_key("http://127.0.0.1:11434/v1", "MY_KEY_ENV") is None
    assert resolve_api_key("http://localhost:8080/v1", "MY_KEY_ENV") is None
    with pytest.raises(EndpointError, match="no API key"):
        resolve_api_key("https://api.example.com/v1", "MY_KEY_ENV")


def test_is_local_endpoint():
    assert is_local_endpoint("http://127.0.0.1:11434/v1")
    assert is_local_endpoint("http://localhost:8080/v1")
    assert not is_local_endpoint("https://api.openai.com/v1")
    assert not is_local_endpoint("https://example.com/v1")


def test_run_probes_mixes_success_and_error():
    with FakeOpenAIServer() as server:
        server.outputs["good"] = "fine"
        server.error_prompts.add("bad")
        client = OpenAIClient(server.endpoint)
        probes = [
            {"id": "a", "prompt": "good", "temperature": 0, "max_tokens": 10,
             "samples": 3},
            {"id": "b", "prompt": "bad", "temperature": 0, "max_tokens": 10,
             "samples": 2},
        ]
        results = run_probes(client, "m", probes)
        assert results[0]["probe_id"] == "a"
        assert results[0]["samples"] == ["fine", "fine", "fine"]
        assert results[0]["errors"] == []
        assert results[0]["fingerprints"] == [None, None, None]
        assert results[0]["output_lengths"] == [4, 4, 4]
        assert results[1]["probe_id"] == "b"
        assert results[1]["samples"] == []
        assert len(results[1]["errors"]) == 2
        assert "HTTP 500" in results[1]["errors"][0]


def test_run_probes_partial_errors_keep_samples():
    with FakeOpenAIServer() as server:
        # First call succeeds, second errors, third succeeds: the
        # fake server cannot vary per call, so simulate partial
        # failure via a flaky wrapper instead.
        calls = {"n": 0}
        real = server.outputs
        real["flaky"] = "stable-answer"
        client = OpenAIClient(server.endpoint)
        orig = client.complete_with_meta

        def flaky(model, prompt, temperature, max_tokens):
            calls["n"] += 1
            if calls["n"] == 2:
                raise EndpointError("boom")
            return orig(model, prompt, temperature, max_tokens)

        client.complete_with_meta = flaky
        probes = [{"id": "f", "prompt": "flaky", "temperature": 0,
                   "max_tokens": 10, "samples": 3}]
        results = run_probes(client, "m", probes)
        assert results[0]["samples"] == ["stable-answer", "stable-answer"]
        assert results[0]["errors"] == ["boom"]
