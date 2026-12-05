"""Unit tests for HermesAdapter model/effort capabilities and request routing."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentloom.worker.adapters import RunContext, create_adapter
from agentloom.worker.adapters.hermes import HermesAdapter, _efforts_for_model, _parse_model_options


SAMPLE_MODEL_OPTIONS = {
    "providers": [
        {
            "slug": "newapi",
            "name": "newapi",
            "is_current": True,
            "models": [
                "deepseek-v4-1-flash",
                "gpt-6.1-sol",
            ],
        }
    ],
    "model": "deepseek-v4-1-flash",
    "provider": "custom",
}


def test_parse_model_options():
    models, providers, default_model, default_provider = _parse_model_options(SAMPLE_MODEL_OPTIONS)
    ids = [m["id"] for m in models]
    assert ids == ["", "deepseek-v4-1-flash", "gpt-6.1-sol"]
    assert models[1]["efforts"] == ["none", "low", "medium", "high"]
    assert models[2]["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert providers == {
        "deepseek-v4-1-flash": "newapi",
        "gpt-6.1-sol": "newapi",
    }
    assert default_model == "deepseek-v4-1-flash"
    assert default_provider == "newapi"


def test_efforts_for_model_non_reasoning():
    assert _efforts_for_model("plain-model", {"reasoning": False}) == []
    assert _efforts_for_model("gpt-6.1-sol") == ["low", "medium", "high", "xhigh", "max"]
    assert _efforts_for_model("deepseek-v4-1-flash") == ["none", "low", "medium", "high"]


def test_capabilities_with_discovered_models():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = SAMPLE_MODEL_OPTIONS

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.get.return_value = mock_resp

    with patch("agentloom.worker.adapters.hermes.httpx.Client", return_value=mock_client):
        adapter = HermesAdapter(api_url="http://127.0.0.1:8642", api_key="secret-k", effort="high")

    caps = adapter.capabilities()
    assert [m["id"] for m in caps["models"]] == ["", "deepseek-v4-1-flash", "gpt-6.1-sol"]
    assert caps["efforts"] == ["none", "low", "medium", "high", "xhigh", "max"]
    assert "settings" in caps["features"]
    assert caps["defaults"] == {"model": "deepseek-v4-1-flash", "effort": "high"}
    assert adapter.build_meta() == {"backend": "hermes-api", "model": "deepseek-v4-1-flash"}
    # Incompatible effort for gpt-6.1-sol ("none") is safely dropped
    assert adapter._effective({"model": "gpt-6.1-sol", "effort": "none"})["effort"] == ""
    assert adapter._effective({"model": "gpt-6.1-sol", "effort": "xhigh"})["effort"] == "xhigh"
    assert adapter._effective({"model": "deepseek-v4-1-flash", "effort": "none"})["effort"] == "none"


def test_capabilities_graceful_fallback_when_discovery_fails():
    with patch("agentloom.worker.adapters.hermes.httpx.Client", side_effect=RuntimeError("conn refused")):
        adapter = HermesAdapter(api_url="http://127.0.0.1:8642", model="deepseek-v4-1-flash", effort="low")

    caps = adapter.capabilities()
    assert [m["id"] for m in caps["models"]] == ["", "deepseek-v4-1-flash"]
    assert caps["defaults"] == {"model": "deepseek-v4-1-flash", "effort": "low"}


def test_build_api_payload_default_and_override():
    adapter = HermesAdapter(api_url="http://127.0.0.1:8642", discover_models=False)
    adapter._model_providers = {"gpt-6.1-sol": "newapi", "deepseek-v4-1-flash": "newapi"}
    adapter._default_provider = "newapi"

    # Default: uses virtual hermes-agent model and omits provider / model_options
    p_default = adapter._build_api_payload("hello", "thr_1")
    assert p_default == {
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": "hello"}],
        "user": "agentloom:thr_1",
    }

    # Explicit override: sets model + provider + model_options.reasoning_effort + system prompt
    p_override = adapter._build_api_payload(
        "hello",
        "thr_1",
        model="gpt-6.1-sol",
        effort="high",
        system_prompt="Be concise.",
    )
    assert p_override == {
        "model": "gpt-6.1-sol",
        "provider": "newapi",
        "model_options": {"reasoning_effort": "high"},
        "messages": [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "hello"},
        ],
        "user": "agentloom:thr_1",
    }


def test_build_cli_cmd():
    adapter = HermesAdapter(api_url=None, hermes_env="/nonexistent", hermes_bin="hermes", discover_models=False)
    assert adapter.adapter_name == "hermes-cli"
    assert adapter._build_cli_cmd("hi") == ["hermes", "chat", "-q", "hi", "-Q"]
    assert adapter._build_cli_cmd("hi", model="gpt-6.1-sol", effort="xhigh") == [
        "hermes",
        "chat",
        "-q",
        "hi",
        "-Q",
        "-m",
        "gpt-6.1-sol",
        "--reasoning",
        "xhigh",
    ]
    # Invalid effort is ignored
    assert adapter._build_cli_cmd("hi", effort="bogus") == ["hermes", "chat", "-q", "hi", "-Q"]


@pytest.mark.asyncio
async def test_run_applies_settings_and_populates_meta():
    adapter = HermesAdapter(api_url="http://127.0.0.1:8642", api_key="k", discover_models=False)
    adapter._model_providers = {"deepseek-v4-1-flash": "newapi"}
    adapter._default_provider = "newapi"

    captured = {}

    async def fake_call_openai_chat(endpoint, headers, payload, timeout, on_chunk=None):
        captured["endpoint"] = endpoint
        captured["headers"] = headers
        captured["payload"] = payload
        if on_chunk:
            await on_chunk("OK")
        return "OK"

    emitted = []

    async def emit(ev):
        emitted.append(ev)

    ctx = RunContext(
        run_id="run_1",
        thread_id="thr_1",
        sender="user",
        content="ping",
        prompt="ping",
        settings={"model": "deepseek-v4-1-flash", "effort": "low"},
        emit=emit,
    )
    with patch("agentloom.worker.adapters.hermes.call_openai_chat", side_effect=fake_call_openai_chat):
        res = await adapter.run(ctx)

    assert res.ok is True
    assert res.text == "OK"
    assert res.meta["model"] == "deepseek-v4-1-flash"
    assert res.meta["effort"] == "low"
    assert isinstance(res.meta["duration_ms"], int)
    assert captured["endpoint"] == "http://127.0.0.1:8642/v1/chat/completions"
    assert captured["payload"]["model"] == "deepseek-v4-1-flash"
    assert captured["payload"]["provider"] == "newapi"
    assert captured["payload"]["model_options"] == {"reasoning_effort": "low"}
    assert emitted == [{"kind": "text", "delta": "OK"}]


@pytest.mark.asyncio
async def test_invoke_reads_settings_from_raw_msg():
    adapter = HermesAdapter(api_url="http://127.0.0.1:8642", discover_models=False)
    adapter._default_provider = "newapi"

    mock_chat = AsyncMock(return_value="reply")
    with patch("agentloom.worker.adapters.hermes.call_openai_chat", mock_chat):
        out = await adapter.invoke(
            "hello",
            "thr_2",
            "user",
            {"settings": {"model": "gpt-6.1-sol", "effort": "medium"}},
        )

    assert out == "reply"
    payload = mock_chat.call_args.args[2]
    assert payload["model"] == "gpt-6.1-sol"
    assert payload["provider"] == "newapi"
    assert payload["model_options"] == {"reasoning_effort": "medium"}


def test_create_adapter_passes_hermes_defaults():
    with patch("agentloom.worker.adapters.hermes.HermesAdapter._discover_models_sync"):
        adapter = create_adapter(
            "hermes",
            api_url="http://127.0.0.1:8642",
            model="deepseek-v4-1-flash",
            effort="high",
            system_prompt="Be brief",
        )
    assert isinstance(adapter, HermesAdapter)
    assert adapter.default_model == "deepseek-v4-1-flash"
    assert adapter.default_effort == "high"
    assert adapter.default_system_prompt == "Be brief"
