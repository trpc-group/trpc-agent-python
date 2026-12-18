# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSH callback recorder for the callbacks example."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from trpc_agent_sdk.context import InvocationContext
from trpc_agent_sdk.models import LlmRequest
from trpc_agent_sdk.models import LlmResponse
from trpc_agent_sdk.tools import BaseTool


def _short(text: str, limit: int = 120) -> str:
    one_line = " ".join(text.split())
    if len(one_line) <= limit:
        return one_line
    return one_line[:limit] + "..."


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _json_text(value: Any) -> str:
    return json.dumps(_plain(value), ensure_ascii=False, sort_keys=True)


def _response_parts(llm_response: LlmResponse) -> tuple[str, str, str]:
    parts = llm_response.content.parts if llm_response.content and llm_response.content.parts else []
    text = "".join(part.text for part in parts if part.text and not part.thought)
    reasoning = "".join(part.text for part in parts if part.text and part.thought)
    calls = ", ".join(f"{part.function_call.name}({_json_text(part.function_call.args)})" for part in parts
                      if part.function_call is not None)
    return text, reasoning, calls


class CallbackRecorder:
    """Record callback arguments and print a readable line for each event."""

    def __init__(self) -> None:
        self.records: list[tuple[str, Any]] = []

    def _record(self, kind: str, payload: Any) -> None:
        self.records.append((kind, payload))

    def before_model(self, ctx: InvocationContext, llm_request: LlmRequest) -> None:
        """Sync ModelCallback run when the DSH run starts producing frames."""

        self._record("before_model", llm_request)
        print(f"\n🔔 [before_model] model={llm_request.model!r}", flush=True)

    async def after_model(self, ctx: InvocationContext, llm_response: LlmResponse) -> None:
        """Async ModelCallback on the converted ``assistant/message`` event."""

        self._record("after_model", llm_response)
        text, reasoning, calls = _response_parts(llm_response)
        usage = llm_response.usage_metadata
        if usage is None:
            usage_text = "None"
        else:
            usage_text = (f"input={usage.prompt_token_count or 0} output={usage.candidates_token_count or 0} "
                          f"total={usage.total_token_count or 0}")
        print(
            f"\n🤖 [after_model] text={_short(text)!r} reasoning={_short(reasoning)!r} "
            f"tool_calls=[{calls}] usage=({usage_text}) interrupted={llm_response.interrupted}",
            flush=True)

    def before_tool(
        self,
        ctx: InvocationContext,
        tool: BaseTool,
        args: dict[str, Any],
        response: Any,
    ) -> None:
        """Sync ToolCallback on a function call part of the assistant event."""

        call_id = getattr(tool, "call_id", None)
        self._record("before_tool", (tool.name, call_id, dict(args)))
        print(
            f"🛠️  [before_tool] call_id={call_id} name={tool.name} "
            f"arguments={_json_text(args)} response={response}",
            flush=True)

    def after_tool(
        self,
        ctx: InvocationContext,
        tool: BaseTool,
        args: dict[str, Any],
        response: Any,
    ) -> None:
        """Sync ToolCallback on the converted ``tool/result`` event."""

        call_id = getattr(tool, "call_id", None)
        result = dict(response) if isinstance(response, dict) else response
        self._record("after_tool", (tool.name, call_id, dict(args), result))
        if isinstance(response, dict):
            content = response.get("result", "")
            is_error = response.get("is_error", False)
            meta = response.get("meta")
        else:
            content = response
            is_error = None
            meta = None
        meta_text = "None" if meta is None else _json_text(meta)
        print(
            f"📊 [after_tool] call_id={call_id} name={tool.name} "
            f"arguments={_json_text(args)} content={_short(str(content))!r} "
            f"is_error={is_error} meta={meta_text}",
            flush=True)
