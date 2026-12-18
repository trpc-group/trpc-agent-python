# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Environment configuration for the DSH custom model key example."""

import os

from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI

# The route keeps a non-empty placeholder credential so llm-pi-ai resolves a
# route key before the per-turn header override is applied. Requests without a
# per-turn DSHRunModel.api_key fail gateway authentication with this value.
_PLACEHOLDER_API_KEY = "unused"
_DEFAULT_SECONDARY_MODEL = "deepseek-v4-flash"
_DEFAULT_PRIMARY_MODEL = "glm53-flash"


def get_model_config() -> tuple[str, tuple[str, str]]:
    """Read the gateway URL and the two configured model names."""

    url = os.getenv("TRPC_AGENT_BASE_URL", "")
    default_model = os.getenv("TRPC_AGENT_MODEL_NAME", "")
    if not url or not default_model:
        raise ValueError("TRPC_AGENT_BASE_URL and TRPC_AGENT_MODEL_NAME must be set "
                         "(see examples/dsh_agent_with_custom/.env.example)")
    secondary_model = os.getenv("TRPC_AGENT_SECOND_MODEL_NAME", "")
    if not secondary_model:
        secondary_model = (_DEFAULT_SECONDARY_MODEL
                           if default_model != _DEFAULT_SECONDARY_MODEL else _DEFAULT_PRIMARY_MODEL)
    if secondary_model == default_model:
        raise ValueError("TRPC_AGENT_SECOND_MODEL_NAME must differ from TRPC_AGENT_MODEL_NAME")
    return url, (default_model, secondary_model)


def get_user_model(user_id: str) -> str:
    """Return the model configured for one user, or the default model."""

    env_name = f"TRPC_AGENT_{user_id.upper()}_MODEL_NAME"
    model_name = os.getenv(env_name, "")
    if model_name:
        return model_name
    return get_model_config()[1][0]


def get_user_api_key(user_id: str) -> str:
    """Return the API key configured for one user."""

    env_name = f"TRPC_AGENT_{user_id.upper()}_API_KEY"
    api_key = os.getenv(env_name, "") or os.getenv("TRPC_AGENT_API_KEY", "")
    if not api_key:
        raise ValueError(f"{env_name} or TRPC_AGENT_API_KEY must be set "
                         "(see examples/dsh_agent_with_custom/.env.example)")
    return api_key


def get_dsh_conf() -> DSHConfig:
    """Build the DSH launch and model configuration."""

    url, model_names = get_model_config()
    return DSHConfig(
        dsh_home="dsh-home",
        profile="custom",
        # DSHConfig.model also accepts list[DSHModelProvider]. When multiple
        # models are configured across providers, exactly one DSHModel must set
        # default=True; this example marks the first model as the default.
        model=DSHModelProvider(
            provider="gateway",
            api=DSHProviderAPI.OPENAI_COMPLETIONS,
            base_url=url,
            models=[
                DSHModel(id=model_names[0], default=True),
                DSHModel(id=model_names[1]),
            ],
            api_key=_PLACEHOLDER_API_KEY,
        ),
    )
