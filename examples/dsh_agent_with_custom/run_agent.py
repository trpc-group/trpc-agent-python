# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Run the DSHAgent custom model, API key, and metadata example."""

import asyncio
import uuid

from dotenv import load_dotenv
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_DSH_SESSION_KEY
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import Part

load_dotenv()

APP_NAME = "dsh_agent_custom_model_demo"
USERS = ("alice", "bob")
QUERY = "Call get_request_metadata and reply with only the user_id from its metadata."


async def _run_query(runner: Runner, user_id: str, session_id: str, query: str) -> str:
    print(f"\n📝 User: {query}")
    print("🤖 Assistant: ", end="", flush=True)

    saw_partial = False
    final_text: list[str] = []
    async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=Content(parts=[Part(text=query)]),
    ):
        if not event.content or not event.content.parts:
            continue

        if event.partial:
            saw_partial = True
            for part in event.content.parts:
                if part.thought:
                    continue
                if part.text:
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


async def _run_user(
    runner: Runner,
    session_service: InMemorySessionService,
    user_id: str,
) -> None:
    from agent.config import get_user_api_key
    from agent.config import get_user_model

    session_id = str(uuid.uuid4())
    await session_service.create_session(
        app_name=APP_NAME,
        user_id=user_id,
        session_id=session_id,
    )

    print(f"\n===== user: {user_id} =====")
    print(f"🆔 Session ID: {session_id[:8]}...")
    print(f"🧠 Model: {get_user_model(user_id)}")
    print(f"🔑 API key source: TRPC_AGENT_{user_id.upper()}_API_KEY or TRPC_AGENT_API_KEY")

    answer = await _run_query(runner, user_id, session_id, QUERY)
    if user_id not in answer:
        raise RuntimeError(f"user {user_id}: expected {user_id!r} in answer, got {answer!r}")

    api_key = get_user_api_key(user_id)
    session = await session_service.get_session(
        app_name=APP_NAME,
        user_id=user_id,
        session_id=session_id,
    )
    calls = [call for event in session.events for call in event.get_function_calls()]
    responses = [response for event in session.events for response in event.get_function_responses()]
    if not any(call.name == "get_request_metadata" for call in calls):
        raise RuntimeError(f"user {user_id}: get_request_metadata tool was not called")
    if not any(response.name == "get_request_metadata" and user_id in str(response.response) for response in responses):
        raise RuntimeError(f"user {user_id}: request metadata tool response did not contain user_id")
    jsonl = session.state.get(TRPC_DSH_SESSION_KEY) if session else None
    if not isinstance(jsonl, str) or not jsonl.strip():
        raise RuntimeError(f"user {user_id}: DSH session snapshot is missing")
    if api_key in jsonl:
        raise RuntimeError(f"user {user_id}: per-turn API key leaked into DSH session JSONL")
    print(f"✅ user {user_id}: answer={answer.strip()!r}, metadata plugin verified, "
          "API key not in DSH session")


async def run_dsh_agent() -> None:
    """Run two users; each turn overrides the route key with that user's key."""

    from agent.agent import root_agent

    await root_agent.init()
    session_service = InMemorySessionService()
    try:
        for user_id in USERS:
            runner = Runner(
                app_name=APP_NAME,
                agent=root_agent,
                session_service=session_service,
                close_session_service_on_close=False,
            )
            try:
                await _run_user(runner, session_service, user_id)
            finally:
                await runner.close()
    finally:
        await session_service.close()
        await root_agent.destroy()

    print("\ncustom model, API key, and request metadata verified")


if __name__ == "__main__":
    asyncio.run(run_dsh_agent())
