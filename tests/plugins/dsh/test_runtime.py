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
from trpc_agent_sdk.plugins.dsh._protocol import EventFrame
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_CANCEL_HANDLER
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_STEER_HANDLER
from trpc_agent_sdk.plugins.dsh._runtime import DSHRuntime


def _dsh_conf(tmp_path, **model_fields):
    provider = model_fields.pop("provider", "openai")
    model_name = model_fields.pop("model", "test-model")
    if provider in ("openai", "openai-responses", "anthropic"):
        model_fields.setdefault("base_url", "http://gateway")
    return DSHConfig(
        profile="test",
        dsh_home=str(tmp_path),
        model=DSHModel(provider=provider, model=model_name, **model_fields),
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


def test_build_model_conf_supports_openai(tmp_path):
    runtime = DSHRuntime(_dsh_conf(
        tmp_path,
        model="deepseek-chat",
        base_url="http://gateway",
        api_key="key",
    ))
    assert runtime.env["TRPC_DSH_API_KEY"] == "key"
    assert "DEEPSEEK_BASE_URL" not in runtime.env
    assert "DEEPSEEK_API_KEY" not in runtime.env
    assert runtime._build_model_conf() == {
        "id": "llm-pi-ai",
        "config": {
            "providers": {
                "openai": {
                    "api": "openai-completions",
                    "baseURL": "http://gateway",
                    "apiKeyEnv": "TRPC_DSH_API_KEY",
                    "models": [{
                        "id": "deepseek-chat"
                    }],
                },
            },
        },
    }


def test_build_model_conf_supports_openai_responses(tmp_path):
    runtime = DSHRuntime(_dsh_conf(
        tmp_path,
        provider="openai-responses",
        model="gpt-5",
        base_url="http://responses",
    ))
    assert runtime._build_model_conf() == {
        "id": "llm-pi-ai",
        "config": {
            "providers": {
                "openai-responses": {
                    "api": "openai-responses",
                    "baseURL": "http://responses",
                    "apiKeyEnv": "TRPC_DSH_API_KEY",
                    "models": [{
                        "id": "gpt-5"
                    }],
                },
            },
        },
    }


def test_build_model_conf_supports_anthropic(tmp_path):
    runtime = DSHRuntime(
        _dsh_conf(
            tmp_path,
            provider="anthropic",
            model="claude-sonnet-4",
            base_url="http://anthropic",
        ))
    assert runtime._build_model_conf() == {
        "id": "llm-pi-ai",
        "config": {
            "providers": {
                "anthropic": {
                    "api": "anthropic-messages",
                    "baseURL": "http://anthropic",
                    "apiKeyEnv": "TRPC_DSH_API_KEY",
                    "models": [{
                        "id": "claude-sonnet-4"
                    }],
                },
            },
        },
    }


def test_deepseek_official_uses_env_instead_of_patch(tmp_path):
    runtime = DSHRuntime(
        _dsh_conf(
            tmp_path,
            provider="deepseek-official",
            model="deepseek-flash",
            base_url="https://api.deepseek.com/anthropic",
            api_key="key",
        ))
    assert runtime.env["DEEPSEEK_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert runtime.env["DEEPSEEK_API_KEY"] == "key"
    assert "TRPC_DSH_API_KEY" not in runtime.env
    assert runtime._build_model_conf() is None


def test_deepseek_official_overrides_user_env(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            env={
                "DEEPSEEK_BASE_URL": "http://user",
                "DEEPSEEK_API_KEY": "user-key",
            },
            model=DSHModel(
                provider="deepseek-official",
                model="deepseek-flash",
                base_url="https://api.deepseek.com/anthropic",
                api_key="model-key",
            ),
        ))
    assert runtime.env["DEEPSEEK_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert runtime.env["DEEPSEEK_API_KEY"] == "model-key"


def test_managed_provider_overrides_user_api_key(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            env={"TRPC_DSH_API_KEY": "user-key"},
            model=DSHModel(
                provider="openai",
                model="m",
                base_url="http://gateway",
                api_key="model-key",
            ),
        ))
    assert runtime.env["TRPC_DSH_API_KEY"] == "model-key"


def test_user_env_fills_missing_api_key(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            env={"TRPC_DSH_API_KEY": "user-key"},
            model=DSHModel(
                provider="openai",
                model="m",
                base_url="http://gateway",
            ),
        ))
    assert runtime.env["TRPC_DSH_API_KEY"] == "user-key"
    assert runtime._build_model_conf() is not None


def test_build_model_conf_leaves_unknown_provider_to_profile(tmp_path):
    runtime = DSHRuntime(
        DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            env={"MY_GATEWAY_API_KEY": "key"},
            model=DSHModel(provider="custom", model="m"),
        ))
    assert runtime.env["MY_GATEWAY_API_KEY"] == "key"
    assert "TRPC_DSH_API_KEY" not in runtime.env
    assert runtime._build_model_conf() is None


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
