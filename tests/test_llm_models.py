"""The model picker (#69): model lists, effort levels, and settings that stay."""

from __future__ import annotations

import json

import pytest

from den_mail import llm
from den_mail.config import Config
from den_mail.llm import anthropic, ollama, openai
from tests.test_llm import Server


@pytest.fixture
def server():
    s = Server()
    yield s
    s.close()


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.delenv(llm.KEY_ENV, raising=False)
    return Config(tmp_path / "config.json")


# ------------------------------------------------------------- model lists

def test_ollama_lists_pulled_models_without_effort(server):
    server.answers["/api/tags"] = (200, {"models": [{"name": "qwen3:8b"}, {"name": "llama3.2:latest"}]})
    models = ollama.Ollama(server.url, "x").models()
    assert [m.id for m in models] == ["llama3.2:latest", "qwen3:8b"]
    assert all(m.efforts == () for m in models)


def test_openai_lists_models_and_offers_effort_to_reasoning_models(server):
    server.answers["/v1/models"] = (200, {"data": [{"id": "gpt-4o-mini"}, {"id": "o4-mini"}, {"id": "gpt-5"}]})
    models = {m.id: m for m in openai.OpenAICompatible(server.url + "/v1", "x").models()}
    assert list(models) == ["gpt-4o-mini", "gpt-5", "o4-mini"]
    assert models["gpt-4o-mini"].efforts == ()
    assert models["o4-mini"].efforts == ("low", "medium", "high") == models["gpt-5"].efforts


def test_openai_sends_reasoning_effort_only_to_reasoning_models(server):
    server.answers["/v1/chat/completions"] = (200, {"choices": [{"message": {"content": "ok"}}]})
    openai.OpenAICompatible(server.url + "/v1", "o4-mini", "k", effort="high").complete("s", "u")
    body = server.requests[-1]["body"]
    assert body["reasoning_effort"] == "high" and "temperature" not in body and "max_tokens" not in body
    assert body["max_completion_tokens"] > 1024
    openai.OpenAICompatible(server.url + "/v1", "gpt-4o-mini", "k", effort="high").complete("s", "u")
    body = server.requests[-1]["body"]
    assert "reasoning_effort" not in body and body["temperature"] == 0.2


def test_anthropic_reads_effort_levels_from_capabilities(server):
    server.answers["/v1/models?limit=1000"] = (200, {"data": [
        {"id": "claude-haiku-4-5", "display_name": "Claude Haiku 4.5",
         "capabilities": {"effort": {"supported": False}}},
        {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "capabilities": {"effort": {
            "supported": True, "low": {"supported": True}, "medium": {"supported": True},
            "high": {"supported": True}, "xhigh": {"supported": True}, "max": {"supported": True}}}},
    ]})
    models = {m.id: m for m in anthropic.Anthropic(server.url, "x", "k").models()}
    assert models["claude-haiku-4-5"].efforts == () and models["claude-haiku-4-5"].title == "Claude Haiku 4.5"
    assert models["claude-opus-5-5"].efforts == ("low", "medium", "high", "xhigh", "max")
    assert server.requests[-1]["headers"]["x-api-key"] == "k"


def test_anthropic_sends_effort_in_output_config(server):
    server.answers["/v1/messages"] = (200, {"content": [{"type": "text", "text": "ok"}]})
    anthropic.Anthropic(server.url, "claude-opus-5-5", "k", effort="low").complete("s", "u")
    body = server.requests[-1]["body"]
    assert body["output_config"] == {"effort": "low"} and "temperature" not in body
    anthropic.Anthropic(server.url, "claude-haiku-4-5", "k", effort="bogus").complete("s", "u")
    assert "output_config" not in server.requests[-1]["body"]


def test_listing_errors_are_llm_errors(server):
    with pytest.raises(llm.LLMError):
        openai.OpenAICompatible(server.url + "/nothing", "x").models()
    with pytest.raises(llm.LLMError, match="Could not reach"):
        ollama.Ollama("http://127.0.0.1:1", "x").models()


# ----------------------------------------------------------------- settings

def test_effort_is_validated_and_passed_to_the_provider(config, server):
    assert llm.effort(config) == ""
    config.set("assistant_effort", "nonsense")
    assert llm.effort(config) == ""
    config.set("assistant_provider", "anthropic")
    config.set("assistant_url", server.url)
    config.set("assistant_effort", "high")
    assert llm.build(config, key="k").effort == "high"
    config.set("assistant_enabled", True)
    a = llm.Assistant(config)
    config.set("assistant_effort", "low")
    assert "effort low" in a.describe()


def test_switching_provider_keeps_each_providers_settings(config):
    config.set("assistant_provider", "openai")
    config.set("assistant_url", "https://api.mistral.ai/v1")
    config.set("assistant_model", "mistral-small")
    config.set("assistant_effort", "")
    llm.switch_provider(config, "anthropic")
    assert config.get("assistant_provider") == "anthropic"
    assert config.get("assistant_url") == "" and config.get("assistant_model") == ""
    config.set("assistant_model", "claude-opus-5-5")
    config.set("assistant_effort", "high")
    llm.switch_provider(config, "openai")
    assert (config.get("assistant_url"), config.get("assistant_model")) == ("https://api.mistral.ai/v1", "mistral-small")
    llm.switch_provider(config, "anthropic")
    assert (config.get("assistant_model"), config.get("assistant_effort")) == ("claude-opus-5-5", "high")
    reopened = Config(config.path)      # and all of it survives a restart
    assert reopened.get("assistant_model") == "claude-opus-5-5"
    assert reopened.get(llm.PER_PROVIDER)["openai"]["model"] == "mistral-small"


def test_a_saved_pi_choice_moves_to_the_default_provider(tmp_path):
    """pi was a provider for a while; a config that chose it comes back on Ollama, with
    Ollama's own remembered settings and nothing of pi left over."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "assistant_provider": "pi", "assistant_url": "pi", "assistant_model": "anthropic/claude-opus-5-5",
        "assistant_effort": "minimal",
        llm.PER_PROVIDER: {"pi": {"url": "pi"}, "ollama": {"url": "", "model": "llama3.2", "effort": ""}}}))
    config = Config(path)
    assert config.get("assistant_provider") == "ollama"
    assert (config.get("assistant_url"), config.get("assistant_model"), config.get("assistant_effort")) == \
        ("", "llama3.2", "")
    assert "pi" not in config.get(llm.PER_PROVIDER)
    assert llm.settings(config)[0].key == "ollama"


def test_availability(monkeypatch):
    monkeypatch.setattr(llm, "load_key", lambda _k: None)
    assert llm.availability(llm.PROVIDERS["anthropic"]) == (False, "No API key yet")
    assert llm.availability(llm.PROVIDERS["openai"], "http://localhost:1234/v1")[0]
    monkeypatch.setattr(llm, "load_key", lambda _k: "k")
    assert llm.availability(llm.PROVIDERS["anthropic"]) == (True, "Key stored")
