# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSH agent example: model and tool callbacks."""

from trpc_agent_sdk.plugins.dsh import DSHAgent

from .callbacks import CallbackRecorder
from .config import get_dsh_conf

callback_recorder = CallbackRecorder()


def create_agent() -> DSHAgent:
    """Create a DSHAgent with model and tool callbacks."""

    return DSHAgent(
        name="dsh_agent",
        description="A DeepSeek Harness agent with model and tool callbacks.",
        dsh_conf=get_dsh_conf(),
        before_model_callback=callback_recorder.before_model,
        after_model_callback=callback_recorder.after_model,
        before_tool_callback=callback_recorder.before_tool,
        after_tool_callback=callback_recorder.after_tool,
    )


root_agent = create_agent()
