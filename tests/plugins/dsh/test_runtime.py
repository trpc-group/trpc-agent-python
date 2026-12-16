# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

import asyncio

import yaml

import pytest

from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI
from trpc_agent_sdk.plugins.dsh._protocol import EventFrame
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_CANCEL_HANDLER
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_STEER_HANDLER
from trpc_agent_sdk.plugins.dsh._runtime import DSHRuntime


def _provider(provider="gateway", models=None, **kwargs):
    return DSHModelProvider(
        provider=provider,
        api=kwargs.pop("api", DSHProviderAPI.OPENAI_COMPLETIONS),
        base_url=kwargs.pop("base_url", "http://gateway"),
        models=[DSHModel(id="test-model")] if models is None else models,
        **kwargs,
    )


def _dsh_conf(tmp_path, provider="gateway", models=None, **provider_fields):
    return DSHConfig(
        profile="test",
        dsh_home=str(tmp_path),
        model=_provider(provider, models=models, **provider_fields),
    )


def _runtime(tmp_path) -> DSHRuntime:
    return DSHRuntime(DSHConfig(profile="test", dsh_home=str(tmp_path)))


def _patch_ids(patch_text):
    patch = yaml.safe_load(patch_text)
    disabled = {entry["id"] for entry in patch if entry.get("disabled")}
    inserted = set()
    for entry in patch:
        for item in entry.get("insert", []):
            inserted.add(item["id"])
    return disabled, inserted


def test_framework_patch_default_installs_session_backend(tmp_path):
    patch = _runtime(tmp_path)._framework_patch(tmp_path, None)
    disabled, inserted = _patch_ids(patch)
    assert "sdk-jsonrpc-server" in disabled
    assert "session-persistence-jsonl" in disabled
    assert inserted == {
        "trpc-session-backend",
        "trpc-request-context",
        "trpc-jsonrpc-server",
    }


def test_framework_patch_custom_persistent_leaves_profile_backend(tmp_path):
    patch = _runtime(tmp_path)._framework_patch(tmp_path, None, custom_persistent=True)
    disabled, inserted = _patch_ids(patch)
    assert "sdk-jsonrpc-server" in disabled
    assert "session-persistence-jsonl" not in disabled
    assert inserted == {
        "trpc-request-context",
        "trpc-jsonrpc-server",
    }


def test_build_model_conf_supports_multiple_providers(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            model=[
                _provider(
                    "team-gateway",
                    models=[
                        DSHModel(id="deepseek-v4-flash", default=True),
                        DSHModel(id="deepseek-v4-pro", max_tokens=4096),
                    ],
                    api_key="key",
                    headers={"X-Tenant": "team"},
                ),
                _provider(
                    "anthropic-proxy",
                    api=DSHProviderAPI.ANTHROPIC_MESSAGES,
                    base_url="http://anthropic",
                    models=[DSHModel(id="claude-sonnet-4")],
                ),
            ],
        ))
    assert runtime.env["TRPC_DSH_TEAM_GATEWAY_API_KEY"] == "key"
    assert runtime.env["TRPC_DSH_ANTHROPIC_PROXY_API_KEY"] == "unused"
    assert runtime._build_model_conf() == {
        "id": "llm-pi-ai",
        "config": {
            "providers": {
                "team-gateway": {
                    "api": "openai-completions",
                    "baseURL": "http://gateway",
                    "apiKeyEnv": "TRPC_DSH_TEAM_GATEWAY_API_KEY",
                    "models": [{
                        "id": "deepseek-v4-flash"
                    }, {
                        "id": "deepseek-v4-pro",
                        "maxTokens": 4096,
                    }],
                    "headers": {
                        "X-Tenant": "team"
                    },
                },
                "anthropic-proxy": {
                    "api": "anthropic-messages",
                    "baseURL": "http://anthropic",
                    "apiKeyEnv": "TRPC_DSH_ANTHROPIC_PROXY_API_KEY",
                    "models": [{
                        "id": "claude-sonnet-4"
                    }],
                },
            },
        },
    }


def test_build_model_conf_without_static_key_keeps_user_headers(tmp_path):
    runtime = DSHRuntime(_dsh_conf(tmp_path, headers={"authorization": "Bearer custom"}))
    route = runtime._build_model_conf()["config"]["providers"]["gateway"]
    assert route["apiKeyEnv"] == "TRPC_DSH_GATEWAY_API_KEY"
    assert runtime.env[route["apiKeyEnv"]] == "unused"
    assert route["headers"] == {"authorization": "Bearer custom"}


@pytest.mark.parametrize("api", [
    DSHProviderAPI.OPENAI_COMPLETIONS,
    DSHProviderAPI.OPENAI_RESPONSES,
    DSHProviderAPI.ANTHROPIC_MESSAGES,
    DSHProviderAPI.GOOGLE_GENERATIVE_AI,
])
def test_build_model_conf_without_static_key_uses_placeholder(tmp_path, api):
    runtime = DSHRuntime(_dsh_conf(tmp_path, api=api, base_url="http://gateway"))
    route = runtime._build_model_conf()["config"]["providers"]["gateway"]
    assert route["apiKeyEnv"] == "TRPC_DSH_GATEWAY_API_KEY"
    assert runtime.env[route["apiKeyEnv"]] == "unused"


def test_build_model_conf_placeholder_does_not_use_user_env(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            env={"TRPC_DSH_GATEWAY_API_KEY": "user-key"},
            model=_provider("gateway"),
        ))
    route = runtime._build_model_conf()["config"]["providers"]["gateway"]
    assert route["apiKeyEnv"] == "TRPC_DSH_GATEWAY_API_KEY"
    assert runtime.env[route["apiKeyEnv"]] == "unused"


def test_build_model_conf_static_key_overrides_placeholder(tmp_path):
    runtime = DSHRuntime(_dsh_conf(tmp_path, api_key="model-key"))
    route = runtime._build_model_conf()["config"]["providers"]["gateway"]
    assert runtime.env[route["apiKeyEnv"]] == "model-key"


def test_framework_patch_passes_provider_apis_to_jsonrpc_server(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            model=[
                _provider(
                    "openai-compatible",
                    models=[DSHModel(id="test-model", default=True)],
                ),
                _provider(
                    "anthropic-proxy",
                    api=DSHProviderAPI.ANTHROPIC_MESSAGES,
                ),
                _provider(
                    "google-proxy",
                    api=DSHProviderAPI.GOOGLE_GENERATIVE_AI,
                ),
            ],
        ))
    patch = yaml.safe_load(runtime._framework_patch(tmp_path, runtime._build_model_conf()))
    servers = [item for entry in patch for item in entry.get("insert", []) if item["id"] == "trpc-jsonrpc-server"]
    assert servers == [{
        "id": "trpc-jsonrpc-server",
        "name": (tmp_path / "trpc-jsonrpc-server.mjs").resolve().as_uri(),
        "config": {
            "providerApis": {
                "openai-compatible": "openai-completions",
                "anthropic-proxy": "anthropic-messages",
                "google-proxy": "google-generative-ai",
            },
        },
    }]


def test_build_model_conf_isolates_static_keys_per_provider(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            model=[
                _provider("gateway-1", models=[DSHModel(id="test-model", default=True)], api_key="key-1"),
                _provider("gateway-2", api_key="key-2"),
            ],
        ))
    routes = runtime._build_model_conf()["config"]["providers"]
    env_1 = routes["gateway-1"]["apiKeyEnv"]
    env_2 = routes["gateway-2"]["apiKeyEnv"]
    assert env_1 != env_2
    assert runtime.env[env_1] == "key-1"
    assert runtime.env[env_2] == "key-2"


def test_build_model_conf_static_key_overrides_user_env(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            env={"TRPC_DSH_GATEWAY_API_KEY": "user-key"},
            model=_provider("gateway", api_key="model-key"),
        ))
    assert runtime.env["TRPC_DSH_GATEWAY_API_KEY"] == "model-key"


def test_build_model_conf_accepts_single_provider(tmp_path):
    runtime = DSHRuntime(_dsh_conf(tmp_path))
    assert list(runtime._build_model_conf()["config"]["providers"]) == ["gateway"]


def test_build_model_conf_is_none_without_model(tmp_path):
    runtime = DSHRuntime(DSHConfig(profile="test", dsh_home=str(tmp_path)))
    assert runtime._build_model_conf() is None


def test_turn_error_extracts_message(tmp_path):
    frame = EventFrame(
        event_type="turn/end",
        data={
            "reason": {
                "kind": "error",
                "error": {
                    "message": "boom"
                },
            },
        },
    )
    assert _runtime(tmp_path)._turn_error(frame) == "boom"


def test_turn_error_ignores_normal_events(tmp_path):
    runtime = _runtime(tmp_path)
    assert runtime._turn_error(EventFrame(
        event_type="turn/end",
        data={"reason": {
            "kind": "done"
        }},
    )) is None
    assert runtime._turn_error(EventFrame(event_type="assistant/message", data={})) is None


class _RecordingClient:

    def __init__(self, error=None, result=None, accepted=True):
        self.requests = []
        self.error = error
        self.result = {"accepted": accepted} if result is None else result

    async def request(self, method, params, *, timeout_seconds=None):
        self.requests.append((method, params, timeout_seconds))
        if self.error is not None:
            raise self.error
        return self.result


def test_cancel_sends_trpc_cancel(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        client = _RecordingClient()
        runtime._client = client

        result = await runtime.cancel("session:demo:u1:s1")

        assert result is True
        assert client.requests == [(TRPC_CANCEL_HANDLER, {"sessionId": "session:demo:u1:s1"}, None)]

    asyncio.run(scenario())


def test_cancel_returns_rejected_when_run_already_settled(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        client = _RecordingClient(result={"accepted": False})
        runtime._client = client

        assert await runtime.cancel("session:demo:u1:s1") is False

    asyncio.run(scenario())


def test_cancel_returns_none_for_malformed_response(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        client = _RecordingClient(result={"accepted": "yes"})
        runtime._client = client

        assert await runtime.cancel("session:demo:u1:s1") is None

    asyncio.run(scenario())


def test_cancel_requires_initialized_runtime(tmp_path):

    async def scenario():
        with pytest.raises(RuntimeError, match="not initialized"):
            await _runtime(tmp_path).cancel("session:demo:u1:s1")

    asyncio.run(scenario())


def test_cancel_logs_request_failure(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        client = _RecordingClient(error=RuntimeError("transport closed"))
        runtime._client = client

        # The turn then ends on its own, so a failed request must not escape.
        result = await runtime.cancel("session:demo:u1:s1")

        assert result is None
        assert client.requests == [(TRPC_CANCEL_HANDLER, {"sessionId": "session:demo:u1:s1"}, None)]

    asyncio.run(scenario())


def test_steer_sends_trpc_steer(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        client = _RecordingClient()
        runtime._client = client
        blocks = [{"type": "text", "text": "also check Beijing"}]

        assert await runtime.steer("session:demo:u1:s1", blocks) is True
        assert client.requests == [(
            TRPC_STEER_HANDLER,
            {
                "sessionId": "session:demo:u1:s1",
                "contentBlocks": blocks
            },
            None,
        )]

    asyncio.run(scenario())


def test_steer_reports_not_accepted(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        runtime._client = _RecordingClient(accepted=False)

        assert await runtime.steer("session:demo:u1:s1", [{"type": "text", "text": "hi"}]) is False

    asyncio.run(scenario())


def test_steer_logs_request_failure(tmp_path):

    async def scenario():
        runtime = _runtime(tmp_path)
        client = _RecordingClient(error=RuntimeError("transport closed"))
        runtime._client = client

        # The turn then continues without the steering; the caller must know.
        assert await runtime.steer("session:demo:u1:s1", [{"type": "text", "text": "hi"}]) is False

    asyncio.run(scenario())


def test_steer_requires_initialized_runtime(tmp_path):

    async def scenario():
        with pytest.raises(RuntimeError, match="not initialized"):
            await _runtime(tmp_path).steer("session:demo:u1:s1", [{"type": "text", "text": "hi"}])

    asyncio.run(scenario())
