# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

import pytest

from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel


def test_dsh_model_to_spec():
    model = DSHModel(
        provider="openai",
        model="deepseek-chat",
        reasoning_effort="high",
        max_tokens=2048,
        base_url="http://gateway",
        api_key="key",
    )
    assert model.to_spec() == {
        "provider": "openai",
        "model": "deepseek-chat",
        "reasoningEffort": "high",
        "maxTokens": 2048,
    }


def test_dsh_model_to_spec_omits_optional_fields():
    model = DSHModel(provider="deepseek-official", model="deepseek-flash")
    assert model.to_spec() == {
        "provider": "deepseek-official",
        "model": "deepseek-flash",
    }


@pytest.mark.parametrize("provider", ["openai", "openai-responses", "anthropic"])
def test_dsh_model_requires_base_url_for_managed_providers(provider):
    with pytest.raises(ValueError, match="base_url"):
        DSHModel(provider=provider, model="m")
    with pytest.raises(ValueError, match="base_url"):
        DSHModel(provider=provider, model="m", base_url="   ")


def test_dsh_model_allows_missing_base_url_for_profile_providers():
    assert DSHModel(provider="deepseek-official", model="deepseek-flash").base_url is None
    assert DSHModel(provider="my-gateway", model="qwen3").base_url is None


@pytest.mark.parametrize("kwargs", [
    {
        "provider": "",
        "model": "m"
    },
    {
        "provider": "   ",
        "model": "m"
    },
    {
        "provider": "openai",
        "model": ""
    },
    {
        "provider": "openai",
        "model": "m",
        "base_url": "   "
    },
    {
        "provider": "openai",
        "model": "m",
        "base_url": "http://gateway",
        "api_key": "   "
    },
    {
        "provider": "openai",
        "model": "m",
        "base_url": "http://gateway",
        "reasoning_effort": ""
    },
    {
        "provider": "openai",
        "model": "m",
        "base_url": "http://gateway",
        "max_tokens": 0
    },
    {
        "provider": "openai",
        "model": "m",
        "base_url": "http://gateway",
        "max_tokens": -1
    },
])
def test_dsh_model_validation(kwargs):
    with pytest.raises(ValueError):
        DSHModel(**kwargs)


def test_dsh_model_api_key_is_not_in_repr():
    model = DSHModel(
        provider="openai",
        model="m",
        base_url="http://gateway",
        api_key="secret",
    )
    assert model.api_key == "secret"
    assert "secret" not in repr(model)


def test_dsh_config_defaults():
    config = DSHConfig(dsh_home="/data/dsh-home", profile="test")
    assert config.dsh_bin is None
    assert config.dsh_home == "/data/dsh-home"
    assert config.profile == "test"
    assert config.patches == ()
    assert config.model is None
    assert config.runtime_cwd is None
    assert config.env == {}
    assert config.initialize_timeout_seconds == 30.0
    assert config.request_timeout_seconds is None
    assert config.shutdown_timeout_seconds == 1.0


def test_dsh_config_env_is_not_shared_between_instances():
    first = DSHConfig(dsh_home="/data/dsh-home", profile="test")
    second = DSHConfig(dsh_home="/data/dsh-home", profile="test")
    first.env["HTTP_PROXY"] = "http://proxy"
    assert second.env == {}


def test_dsh_config_rejects_missing_dsh_home():
    with pytest.raises(ValueError, match="dsh_home"):
        DSHConfig(profile="test")
    with pytest.raises(ValueError, match="dsh_home"):
        DSHConfig(dsh_home="", profile="test")
    with pytest.raises(ValueError, match="dsh_home"):
        DSHConfig(dsh_home="   ", profile="test")


def test_dsh_config_rejects_empty_profile():
    with pytest.raises(ValueError, match="profile"):
        DSHConfig(dsh_home="/data/dsh-home", profile="   ")
    with pytest.raises(ValueError, match="profile"):
        DSHConfig(dsh_home="/data/dsh-home")


def test_dsh_config_is_mutable():
    config = DSHConfig(
        dsh_home="/data/dsh-home",
        profile="test",
        model=DSHModel(provider="openai", model="first", base_url="http://gateway"),
    )
    config.model = DSHModel(provider="openai", model="second", base_url="http://gateway")
    assert config.model is not None
    assert config.model.model == "second"
