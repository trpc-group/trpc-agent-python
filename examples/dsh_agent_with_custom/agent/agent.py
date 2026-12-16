# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSH agent example: per-turn model and API key selected for each user."""

from trpc_agent_sdk.context import InvocationContext
from trpc_agent_sdk.plugins.dsh import DSHAgent
from trpc_agent_sdk.plugins.dsh import DSHRunInput

from .config import get_dsh_conf
from .config import get_user_api_key
from .config import get_user_model


async def custom_dsh_input(
    ctx: InvocationContext,
    run_input: DSHRunInput,
) -> None:
    """Attach this turn's model, API key, and metadata for the current user."""

    # Mutate run_input in place; returning a replacement is not supported.
    # The callback can adjust:
    # - session_id: stable DSH session id; changing it must stay consistent
    #   with the JSONL header and the server-side session subscription.
    # - content_blocks: content DSH receives for this turn; append, remove, or
    #   rewrite text, image, file, or plugin-defined blocks.
    # - cwd: working directory for a newly created DSH session; ignored when
    #   an existing session is resumed.
    # - jsonl: full DSH session snapshot; assign it only when
    #   custom_persistent=False. With custom_persistent=True it is None and
    #   must stay None because the profile persistence plugin owns the state.
    # - meta: business metadata forwarded as session/trpc-prompt `meta`; user
    #   JS plugins read it through ctx.get('trpcRequestContext').
    # - model: this turn's model selection; change provider, model, or
    #   reasoning_effort to switch models, or set api_key to override the
    #   provider route credential for this turn. The server strips api_key
    #   before agent.model.select() and applies it as an auth header.
    #
    # Validation happens after this callback returns, not here: the framework
    # checks content_blocks, cwd, jsonl, meta, and the model selection before
    # sending the prompt, and the JS server validates per-turn api_key.
    if run_input.model is None:
        raise RuntimeError("DSHConfig.model must configure a default model for this example")
    run_input.model.model = get_user_model(ctx.user_id)
    run_input.model.api_key = get_user_api_key(ctx.user_id)
    # Per-turn metadata for DSH profile plugins. It is forwarded in
    # session/trpc-prompt `meta` and read by request-context-tool.mjs through
    # ctx.get('trpcRequestContext') using the DSH session id.
    run_input.meta["user_id"] = ctx.user_id
    run_input.meta["invocation_id"] = ctx.invocation_id


def create_agent() -> DSHAgent:
    """Create a DSHAgent that runs the custom profile under dsh-home/profiles/custom."""

    return DSHAgent(
        name="dsh_agent",
        description="A DeepSeek Harness agent with per-user API keys.",
        dsh_conf=get_dsh_conf(),
        custom_dsh_input=custom_dsh_input,
    )


root_agent = create_agent()
