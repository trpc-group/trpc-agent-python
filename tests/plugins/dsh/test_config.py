# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

import pytest

from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI
from trpc_agent_sdk.plugins.dsh import DSHRunModel


def _provider(provider="gateway", models=None, **kwargs):
    return DSHModelProvider(
        provider=provider,
        api=DSHProviderAPI.OPENAI_COMPLETIONS,
        base_url="http://gateway",
        models=[DSHModel(id="m1"), DSHModel(id="m2")] if models is None else models,
        **kwargs,
    )


def test_provider_api_enum_values():
    assert DSHProviderAPI.OPENAI_COMPLETIONS.value == "openai-completions"
    assert DSHProviderAPI.OPENAI_RESPONSES.value == "openai-responses"
    assert DSHProviderAPI.ANTHROPIC_MESSAGES.value == "anthropic-messages"
    assert DSHProviderAPI.GOOGLE_GENERATIVE_AI.value == "google-generative-ai"


def test_selected_model_to_spec():
    assert DSHRunModel(provider="p", model="m").to_spec() == {"provider": "p", "model": "m"}
    assert DSHRunModel(provider="p", model="m", reasoning_effort="high").to_spec() == {
        "provider": "p",
        "model": "m",
        "reasoningEffort": "high",
    }


def test_selected_model_api_key_to_spec_and_repr():
    model = DSHRunModel(provider="p", model="m", api_key="secret")
    assert model.to_spec() == {
        "provider": "p",
        "model": "m",
        "apiKey": "secret",
    }
    assert "secret" not in repr(model)


def test_api_key_whitespace_is_stripped():
    model = DSHRunModel(provider="p", model="m", api_key="  secret\n")
    assert model.api_key == "secret"
    assert model.to_spec()["apiKey"] == "secret"

    provider = DSHModelProvider(
        provider="p",
        api=DSHProviderAPI.OPENAI_COMPLETIONS,
        base_url="http://gateway",
        models=[DSHModel(id="m")],
        api_key="\tsecret  ",
    )
    assert provider.api_key == "secret"


@pytest.mark.parametrize("kwargs, match", [
    ({
        "provider": "",
        "model": "m"
    }, "provider"),
    ({
        "provider": "p",
        "model": ""
    }, "model"),
    ({
        "provider": "p",
        "model": "m",
        "reasoning_effort": ""
    }, "reasoning_effort"),
    ({
        "provider": "p",
        "model": "m",
        "api_key": "   "
    }, "api_key"),
])
def test_selected_model_validation(kwargs, match):
    with pytest.raises(ValueError, match=match):
        DSHRunModel(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {
        "id": ""
    },
    {
        "id": "   "
    },
    {
        "id": "m",
        "max_tokens": 0
    },
    {
        "id": "m",
        "max_tokens": -1
    },
    {
        "id": "m",
        "reasoning_effort": ""
    },
])
def test_dsh_model_validation(kwargs):
    with pytest.raises(ValueError):
        DSHModel(**kwargs)


def test_dsh_model_provider_defaults_and_repr():
    provider = DSHModelProvider(
        provider="team-gateway",
        api="openai-completions",
        base_url="http://gateway",
        models=[DSHModel(id="m1")],
        api_key="secret",
    )
    assert provider.api is DSHProviderAPI.OPENAI_COMPLETIONS
    assert provider.api_key == "secret"
    assert "secret" not in repr(provider)


@pytest.mark.parametrize("kwargs, match", [
    ({
        "provider": "",
        "api": DSHProviderAPI.OPENAI_COMPLETIONS,
        "base_url": "http://gateway",
        "models": [DSHModel(id="m")],
    }, "provider"),
    ({
        "provider": "p",
        "api": "not-a-protocol",
        "base_url": "http://gateway",
        "models": [DSHModel(id="m")],
    }, "api"),
    ({
        "provider": "p",
        "api": DSHProviderAPI.OPENAI_COMPLETIONS,
        "base_url": "   ",
        "models": [DSHModel(id="m")],
    }, "base_url"),
    ({
        "provider": "p",
        "api": DSHProviderAPI.OPENAI_COMPLETIONS,
        "base_url": "http://gateway",
        "models": [],
    }, "models"),
    ({
        "provider": "p",
        "api": DSHProviderAPI.OPENAI_COMPLETIONS,
        "base_url": "http://gateway",
        "models": [DSHModel(id="m"), DSHModel(id="m")],
    }, "duplicate model"),
    ({
        "provider": "p",
        "api": DSHProviderAPI.OPENAI_COMPLETIONS,
        "base_url": "http://gateway",
        "models": [DSHModel(id="m")],
        "api_key": "   ",
    }, "api_key"),
])
def test_dsh_model_provider_validation(kwargs, match):
    with pytest.raises(ValueError, match=match):
        DSHModelProvider(**kwargs)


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
    assert config.default_model() is None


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


def test_dsh_config_rejects_empty_provider_list():
    with pytest.raises(ValueError, match="list"):
        DSHConfig(dsh_home="/data/dsh-home", profile="test", model=[])


def test_dsh_config_rejects_duplicate_provider_ids():
    with pytest.raises(ValueError, match="duplicate"):
        DSHConfig(
            dsh_home="/data/dsh-home",
            profile="test",
            model=[_provider("gw"), _provider("gw")],
        )


def test_dsh_config_single_model_becomes_default():
    model = DSHModel(id="m1", reasoning_effort="high")
    config = DSHConfig(
        dsh_home="/data/dsh-home",
        profile="test",
        model=DSHModelProvider(
            provider="only",
            api=DSHProviderAPI.OPENAI_COMPLETIONS,
            base_url="http://gateway",
            models=[model],
        ),
    )
    assert model.default is False
    assert config.default_model() == DSHRunModel(
        provider="only",
        model="m1",
        reasoning_effort="high",
    )


def test_dsh_config_default_model_does_not_mutate_shared_models():
    shared = DSHModel(id="shared")
    first = DSHConfig(
        dsh_home="/data/dsh-home",
        profile="test",
        model=_provider("first", [shared]),
    )
    assert first.default_model() == DSHRunModel(provider="first", model="shared")
    assert shared.default is False

    second = DSHConfig(
        dsh_home="/data/dsh-home",
        profile="test",
        model=[
            _provider("first", [shared]),
            _provider("second", [DSHModel(id="explicit", default=True)]),
        ],
    )
    assert second.default_model() == DSHRunModel(provider="second", model="explicit")


def test_dsh_config_multiple_models_require_one_default():
    with pytest.raises(ValueError, match="default=True"):
        DSHConfig(
            dsh_home="/data/dsh-home",
            profile="test",
            model=_provider("gw"),
        )


def test_dsh_config_multiple_models_reject_multiple_defaults():
    with pytest.raises(ValueError, match="default=True"):
        DSHConfig(
            dsh_home="/data/dsh-home",
            profile="test",
            model=_provider(
                "gw",
                models=[DSHModel(id="m1", default=True),
                        DSHModel(id="m2", default=True)],
            ),
        )


def test_dsh_config_extracts_explicit_default_model():
    config = DSHConfig(
        dsh_home="/data/dsh-home",
        profile="test",
        model=[
            _provider("first", [DSHModel(id="a"), DSHModel(id="b")]),
            _provider("second", [DSHModel(id="c", reasoning_effort="high", default=True),
                                 DSHModel(id="d")]),
        ],
    )
    assert config.default_model() == DSHRunModel(
        provider="second",
        model="c",
        reasoning_effort="high",
    )


def test_dsh_config_revalidates_after_model_change():
    config = DSHConfig(
        dsh_home="/data/dsh-home",
        profile="test",
        model=_provider("first", [DSHModel(id="m1")]),
    )
    config.model = _provider("second", [DSHModel(id="other")])
    assert config.default_model() == DSHRunModel(
        provider="second",
        model="other",
    )
