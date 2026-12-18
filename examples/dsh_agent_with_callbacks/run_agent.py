# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSHAgent callbacks demo: observe model and tool events through callbacks.

The agent registers one callback for each DSH callback type:

- ``before_model_callback`` when the run starts producing DSH frames
- ``after_model_callback`` on the converted ``assistant/message`` event
- ``before_tool_callback`` on function calls in the assistant event
- ``after_tool_callback`` on the converted ``tool/result`` event

Callbacks use the existing framework signatures and receive the live converted
objects; their return values are ignored and in-place changes to those objects
are kept in the emitted event. Any exception is logged without stopping the DSH
turn. The demo callbacks only read the objects they receive. The demo runs one
query that calls the deterministic ``get_weather_report`` tool and checks the
callback sequence and objects.

Run with:

    python3 run_agent.py
"""

import asyncio
import uuid
from typing import Any

from dotenv import load_dotenv
from trpc_agent_sdk.models import LlmRequest
from trpc_agent_sdk.models import LlmResponse
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import Part

load_dotenv()

APP_NAME = "dsh_agent_callbacks_demo"
USER_ID = "demo_user"
QUERY = "What's the current weather in Beijing? Use the weather tool and answer with the result."


async def _run_query(runner: Runner, session_id: str) -> str:
    print(f"\n📝 User: {QUERY}")
    print("🤖 Assistant: ", end="", flush=True)

    saw_partial = False
    final_text: list[str] = []
    async for event in runner.run_async(
            user_id=USER_ID,
            session_id=session_id,
            new_message=Content(parts=[Part(text=QUERY)]),
    ):
        if not event.content or not event.content.parts:
            continue

        if event.partial:
            saw_partial = True
            for part in event.content.parts:
                if part.text and not part.thought:
                    print(part.text, end="", flush=True)
            continue

        for part in event.content.parts:
            if part.function_call:
                print(f"\n🔧 [Tool Call: {part.function_call.name}({part.function_call.args})]")
            elif part.function_response:
                print(f"📊 [Tool Result: {part.function_response.response}]")
            elif part.text and not part.thought:
                final_text.append(part.text)

    answer = "".join(final_text)
    if not saw_partial and answer:
        print(answer, end="", flush=True)
    print()
    return answer


def _verify_callbacks(records: list[tuple[str, Any]], answer: str) -> None:
    kinds = [kind for kind, _ in records]
    before_models = [payload for kind, payload in records if kind == "before_model"]
    after_models = [payload for kind, payload in records if kind == "after_model"]
    before_tools = [payload for kind, payload in records if kind == "before_tool"]
    after_tools = [payload for kind, payload in records if kind == "after_tool"]

    expected_prefix = ["before_model", "after_model", "before_tool", "after_tool"]
    if kinds[:4] != expected_prefix:
        raise RuntimeError(f"unexpected callback order: {kinds}")
    if not before_models or not after_models or not before_tools or not after_tools:
        raise RuntimeError(f"missing callback records: {kinds}")

    first_request = before_models[0]
    if not isinstance(first_request, LlmRequest):
        raise RuntimeError(f"before_model did not receive LlmRequest: {type(first_request)}")
    if first_request.model is not None or first_request.contents:
        raise RuntimeError("before_model should receive an empty LlmRequest")

    first_response = after_models[0]
    if not isinstance(first_response, LlmResponse):
        raise RuntimeError(f"after_model did not receive LlmResponse: {type(first_response)}")
    if first_response.partial is not False:
        raise RuntimeError("after_model LlmResponse should be a complete response")
    if first_response.usage_metadata is None:
        raise RuntimeError("after_model LlmResponse is missing usage_metadata")
    response_parts = first_response.content.parts if first_response.content else []
    first_tool_call = next(
        (part.function_call
         for part in response_parts if part.function_call and part.function_call.name == "get_weather_report"),
        None,
    )
    if first_tool_call is None:
        raise RuntimeError(f"after_model LlmResponse has no get_weather_report tool call: {first_response}")
    if dict(first_tool_call.args).get("city") != "Beijing":
        raise RuntimeError(f"unexpected after_model tool call arguments: {first_tool_call.args}")

    before_name, before_call_id, before_args = before_tools[0]
    if before_name != "get_weather_report" or before_args.get("city") != "Beijing":
        raise RuntimeError(f"unexpected before_tool callback arguments: {before_tools[0]}")

    after_name, after_call_id, after_args, after_response = after_tools[0]
    if after_call_id != before_call_id:
        raise RuntimeError(f"tool result call id does not match tool call: {after_call_id}")
    if after_name != "get_weather_report":
        raise RuntimeError(f"after_tool callback lost the tool name: {after_name}")
    if after_args.get("city") != "Beijing":
        raise RuntimeError(f"after_tool callback lost the arguments: {after_args}")
    if after_response.get("is_error") is True:
        raise RuntimeError(f"weather tool returned an error: {after_response}")
    content = after_response.get("result", "")
    if "Beijing" not in content or "25°C" not in content:
        raise RuntimeError(f"unexpected weather tool result: {content!r}")

    final_texts = [
        part.text for response in after_models[1:] for part in (response.content.parts if response.content else [])
        if part.text and not part.thought
    ]
    if not any(text.strip() for text in final_texts):
        raise RuntimeError("final assistant text was not observed by after_model_callback")
    if not answer.strip():
        raise RuntimeError("agent returned an empty final answer")
    if "Beijing" not in answer and "25" not in answer:
        raise RuntimeError(f"final answer does not mention the weather result: {answer!r}")


async def main() -> None:
    from agent.agent import callback_recorder
    from agent.agent import root_agent

    await root_agent.init()

    session_id = str(uuid.uuid4())
    session_service = InMemorySessionService()
    runner = Runner(
        app_name=APP_NAME,
        agent=root_agent,
        session_service=session_service,
        close_session_service_on_close=False,
    )

    print(f"session={session_id}")
    try:
        answer = await _run_query(runner, session_id)
    finally:
        await runner.close()
        await root_agent.destroy()

    _verify_callbacks(callback_recorder.records, answer)
    print(f"callback events: {[kind for kind, _ in callback_recorder.records]}")
    print("model and tool callbacks verified")


if __name__ == "__main__":
    asyncio.run(main())
