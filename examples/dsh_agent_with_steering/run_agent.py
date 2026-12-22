# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Steering demo for DSHAgent.

The first query asks for Beijing weather. Once the model emits its first tool
call, a second Runner sends a steering message that corrects the city to
Shanghai. DSHAgent forwards the message to DSH on that same frame, while the
tool is still running, so DSH claims it at the start of the next step together
with the tool result and the model checks Shanghai in the same turn.

Run with:

    python3 run_agent.py
"""

import asyncio
import json
import time
import uuid

from dotenv import load_dotenv

from trpc_agent_sdk.plugins.dsh._protocol import TRPC_DSH_SESSION_KEY
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import Part

load_dotenv()

APP_NAME = "dsh_agent_steering_demo"
USER_ID = "demo_user"
QUERY = "What's the current weather in Beijing? Use the weather tool and answer with the result."
STEERING_TEXT = ("Sorry, I said it wrong. Please check Shanghai's weather instead. "
                 "Use the weather tool for Shanghai and answer with that result.")


def _create_runner(session_service: InMemorySessionService) -> Runner:
    from agent.agent import root_agent
    return Runner(
        app_name=APP_NAME,
        agent=root_agent,
        session_service=session_service,
        close_session_service_on_close=False,
    )


def _elapsed(start: float) -> str:
    return f"{time.monotonic() - start:.2f}s"


def _snapshot_summary(jsonl: str) -> str:
    """Summarize one DSH session JSONL snapshot for the console."""

    records = [json.loads(line) for line in jsonl.splitlines() if line.strip()]
    events = records[1:]
    user_messages = [event for event in events if event.get("type") == "user/message"]
    turn_ends = [event["data"]["reason"]["kind"] for event in events if event.get("type") == "turn/end"]
    return f"events={len(events)} user/message={len(user_messages)} turn/end={turn_ends}"


async def _print_snapshot(session_service: InMemorySessionService, session_id: str) -> None:
    """Print what DSH recorded: the steering is one more ``user/message``."""

    session = await session_service.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=session_id)
    jsonl = session.state.get(TRPC_DSH_SESSION_KEY) if session else None
    if not isinstance(jsonl, str):
        print("DSH snapshot: none")
        return
    print(f"DSH snapshot: {_snapshot_summary(jsonl)}")


async def _print_session_events(session_service: InMemorySessionService, session_id: str) -> None:
    """Print the tRPC session events, including the hidden steering event."""

    session = await session_service.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=session_id)
    print("session events:")
    for index, event in enumerate(session.events if session else []):
        calls = [f"{call.name}({call.args})" for call in event.get_function_calls()]
        responses = [f"{response.name}->{response.response}" for response in event.get_function_responses()]
        print(f"  [{index}] author={event.author} visible={event.visible} "
              f"text={event.get_text()!r} calls={calls} responses={responses}")


async def main() -> None:
    from agent.agent import root_agent

    await root_agent.init()

    session_id = str(uuid.uuid4())
    session_service = InMemorySessionService()
    try:
        runner = _create_runner(session_service)
        steering_runner = _create_runner(session_service)

        start = time.monotonic()
        steering_status = None
        cities = []
        seen_calls = set()
        seen_responses = set()
        final_parts = []

        print(f"session={session_id}")
        print(f"user: {QUERY}")
        print("assistant: ", end="", flush=True)

        try:
            async for event in runner.run_async(
                    user_id=USER_ID,
                    session_id=session_id,
                    new_message=Content(parts=[Part.from_text(text=QUERY)]),
            ):
                if event.partial and event.content:
                    for part in event.content.parts:
                        if part.text and not part.thought:
                            print(part.text, end="", flush=True)
                elif event.content:
                    for part in event.content.parts:
                        if part.text and not part.thought:
                            final_parts.append(part.text)

                for call in event.get_function_calls():
                    call_key = (call.id, call.name, str(call.args))
                    if call_key in seen_calls:
                        continue
                    seen_calls.add(call_key)
                    city = (call.args or {}).get("city")
                    print(f"\n[{_elapsed(start)}] [function call] {call.name}({call.args})")
                    if city:
                        cities.append(city)

                    # Send steering while the first weather tool is running. The
                    # agent resumes only after this loop body returns, so the
                    # message is already queued when DSHAgent reaches its steering
                    # checkpoint for this frame and sends it to DSH right away.
                    if steering_status is None:
                        steering_status = await steering_runner.send_steering(
                            user_id=USER_ID,
                            session_id=session_id,
                            content=Content(role="user", parts=[Part.from_text(text=STEERING_TEXT)]),
                        )
                        print(f"[{_elapsed(start)}] [steering] status={steering_status} "
                              f"text={STEERING_TEXT!r}")

                for response in event.get_function_responses():
                    response_key = (response.id, response.name)
                    if response_key in seen_responses:
                        continue
                    seen_responses.add(response_key)
                    print(f"\n[{_elapsed(start)}] [function response] {response.name}: {response.response}")
        finally:
            await runner.close()
            await steering_runner.close()
            await root_agent.destroy()

        final_text = "".join(final_parts)
        print()
        print(f"function call cities: {cities}")
        print(f"final answer: {final_text}")
        await _print_snapshot(session_service, session_id)
        await _print_session_events(session_service, session_id)

        if steering_status is None:
            raise RuntimeError("steering was not sent")
        if not steering_status.ok:
            raise RuntimeError(f"steering was not accepted: {steering_status.error_msg}")
        if cities[:2] != ["Beijing", "Shanghai"]:
            raise RuntimeError(f"steering was not applied: tool call cities={cities}")
        if not final_text.strip():
            raise RuntimeError("agent returned an empty final answer")

        print("steering verified")
    finally:
        await session_service.close()


if __name__ == "__main__":
    asyncio.run(main())
