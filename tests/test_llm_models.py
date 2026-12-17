"""The model picker (#69): model lists, effort levels, pi over RPC, and settings that stay."""

from __future__ import annotations

import json
import os
import sys
import textwrap

import pytest

from den_mail import llm
from den_mail.config import Config
from den_mail.llm import anthropic, ollama, openai, pi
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


def test_pi_ignores_a_server_url_left_from_another_provider(config):
    config.set("assistant_provider", "pi")
    config.set("assistant_url", "http://localhost:11434")
    assert llm.settings(config)[1] == "pi"


def test_availability(monkeypatch):
    monkeypatch.setattr(llm, "load_key", lambda _k: None)
    assert llm.availability(llm.PROVIDERS["anthropic"]) == (False, "No API key yet")
    assert llm.availability(llm.PROVIDERS["openai"], "http://localhost:1234/v1")[0]
    monkeypatch.setattr(llm, "load_key", lambda _k: "k")
    assert llm.availability(llm.PROVIDERS["anthropic"]) == (True, "Key stored")
    monkeypatch.setattr(pi, "find", lambda _c: None)
    assert llm.availability(llm.PROVIDERS["pi"]) == (False, "Not installed")


# ----------------------------------------------------------------------- pi

FAKE_PI = textwrap.dedent('''\
    #!{python}
    """A stand-in for `pi --mode rpc`: answers the commands Den Mail sends."""
    import json, os, sys
    log = open(os.environ["FAKE_PI_LOG"], "a")
    log.write(json.dumps(sys.argv[1:]) + "\\n")
    if os.environ.get("FAKE_PI_DIE"):
        sys.stderr.write("Error: unknown option --no-prompt-templates\\n")
        sys.exit(2)
    state = {{"model": None, "level": None}}
    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
    for line in sys.stdin:
        cmd = json.loads(line)
        log.write(line); log.flush()
        rid, kind = cmd.get("id"), cmd["type"]
        ok = {{"type": "response", "id": rid, "command": kind, "success": True}}
        if kind == "get_available_models":
            send({{**ok, "data": {{"models": [
                {{"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "provider": "anthropic", "reasoning": True}},
                {{"id": "gpt-4o-mini", "name": "GPT-4o mini", "provider": "openai", "reasoning": False}}]}}}})
        elif kind == "set_model":
            if cmd["modelId"] == "missing":
                send({{"type": "response", "id": rid, "command": kind, "success": False,
                      "error": "Model not found: x/missing"}})
            else:
                state["model"] = cmd["provider"] + "/" + cmd["modelId"]; send({{**ok, "data": {{}}}})
        elif kind == "set_thinking_level":
            state["level"] = cmd["level"]; send(ok)
        elif kind == "prompt":
            send({{**ok, "data": {{"disposition": "started"}}}})
            send({{"type": "agent_start"}})
            send({{"type": "agent_end", "messages": []}})
            send({{"type": "agent_settled"}})
        elif kind == "get_last_assistant_text":
            send({{**ok, "data": {{"text": "summary by %s at %s" % (state["model"], state["level"])}}}})
''')


class FakePi(str):
    """The script's path, with the log of what it was sent."""

    def __new__(cls, path: str, log):
        obj = super().__new__(cls, path)
        obj.log = log
        return obj


@pytest.fixture
def fake_pi(tmp_path, monkeypatch):
    exe = tmp_path / "pi"
    exe.write_text(FAKE_PI.format(python=sys.executable))
    exe.chmod(0o755)
    log = tmp_path / "pi.log"
    monkeypatch.setenv("FAKE_PI_LOG", str(log))
    monkeypatch.delenv("FAKE_PI_DIE", raising=False)
    return FakePi(str(exe), log)


def test_pi_lists_its_models_after_the_handshake(fake_pi):
    models = pi.Pi(str(fake_pi), "").models()
    assert [m.id for m in models] == ["anthropic/claude-opus-5-5", "openai/gpt-4o-mini"]
    assert models[0].title == "Claude Opus 5.5 (anthropic)"
    assert models[0].efforts == pi.EFFORT_LEVELS and models[1].efforts == ()
    args = json.loads(fake_pi.log.read_text().splitlines()[0])
    for flag in ("--mode", "rpc", "--no-session", "--no-tools", "--no-extensions", "--no-skills", "--no-context-files"):
        assert flag in args


def test_pi_answers_with_the_chosen_model_and_effort(fake_pi):
    p = pi.Pi(str(fake_pi), "anthropic/claude-opus-5-5", effort="high", timeout=20)
    assert p.complete("Summarise.", "the mail") == "summary by anthropic/claude-opus-5-5 at high"
    args = json.loads(fake_pi.log.read_text().splitlines()[0])
    assert args[args.index("--system-prompt") + 1] == "Summarise."
    assert p.check() == "pi offers anthropic/claude-opus-5-5"


def test_pi_errors_come_back_as_llm_errors(fake_pi, monkeypatch, tmp_path):
    with pytest.raises(llm.LLMError, match="Model not found"):
        pi.Pi(str(fake_pi), "x/missing", timeout=20).complete("s", "u")
    with pytest.raises(llm.LLMError, match="not installed"):
        pi.Pi(str(tmp_path / "nope"), "").models()
    monkeypatch.setenv("FAKE_PI_DIE", "1")
    with pytest.raises(llm.LLMError, match="unknown option"):
        pi.Pi(str(fake_pi), "").models()


def test_pi_is_found_beyond_a_bare_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".npm-global/bin").mkdir(parents=True)
    exe = home / ".npm-global/bin/pi"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert pi.find("pi") == str(exe)
    assert pi.find(str(exe)) == str(exe)
    assert pi.find(str(home / "missing")) is None


def test_build_makes_pi_from_the_config(config, fake_pi):
    config.set("assistant_provider", "pi")
    config.set("assistant_url", str(fake_pi))
    config.set("assistant_model", "openai/gpt-4o-mini")
    config.set("assistant_effort", "low")
    provider = llm.build(config)
    assert isinstance(provider, pi.Pi) and provider.effort == "low"
    config.set("assistant_enabled", True)
    assert "through pi" in llm.Assistant(config).describe()
    assert os.path.basename(provider.command) == "pi"
