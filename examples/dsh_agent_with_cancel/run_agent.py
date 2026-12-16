# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSHAgent cancellation demo: cancel during streaming and during tool execution.

Three scenarios share one tRPC session, so the DSH session JSONL keeps
accumulating across them:

1. cancel while DSH is streaming an answer;
2. cancel while the slow ``sleep`` tool is running;
3. ask a follow-up question to prove the session is still usable and that the
   aborted turns are part of the DSH history.
"""

import asyncio
import json
import uuid
from collections.abc import Awaitable
from collections.abc import Callable

from dotenv import load_dotenv
from trpc_agent_sdk.events import AgentCancelledEvent
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_DSH_SESSION_KEY
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import Part

load_dotenv()

APP_NAME = "dsh_agent_cancel_demo"
USER_ID = "alice"

# DSHAgent checks the cancel signal once per frame, so a cancel that arrives
# while a tool runs is delivered after the tool returns. The wait therefore
# covers the tool plus the settle and the JSONL fetch, which takes longer than
# the 1s default of Runner.cancel_run_async.
CANCEL_WAIT_SECONDS = 30.0
TRIGGER_TIMEOUT_SECONDS = 60.0

STREAM_QUERY = "不要调用任何工具，直接用中文写一篇不少于 800 字的自我介绍，详细说明你能做什么。"
TOOL_QUERY = "请调用 sleep 工具睡眠 5 秒，醒来后只回复 done。不要做别的事。"
FOLLOW_UP_QUERY = "刚才发生了什么？请用一句话回答。"

EventCallback = Callable[[object], Awaitable[None]]


def _snapshot_summary(jsonl: str) -> str:
    """Summarize one DSH session JSONL snapshot for the console."""

    records = [json.loads(line) for line in jsonl.splitlines() if line.strip()]
    events = records[1:]
    turn_ends = [event["data"]["reason"]["kind"] for event in events if event.get("type") == "turn/end"]
    return f"events={len(events)} turn/end={turn_ends}"


async def _print_snapshot(session_service: InMemorySessionService, session_id: str) -> None:
    session = await session_service.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=session_id)
    jsonl = session.state.get(TRPC_DSH_SESSION_KEY) if session else None
    if not isinstance(jsonl, str):
        print("📦 DSH snapshot: none")
        return
    print(f"📦 DSH snapshot: {_snapshot_summary(jsonl)}")


async def run_query(
    runner: Runner,
    session_id: str,
    query: str,
    on_event: EventCallback | None = None,
) -> bool:
    """Run one query and return whether the run was cancelled."""

    print(f"\n📝 User: {query}")
    print("🤖 Assistant: ", end="", flush=True)

    cancelled = False
    saw_partial = False
    final_text: list[str] = []
    async for event in runner.run_async(
            user_id=USER_ID,
            session_id=session_id,
            new_message=Content(parts=[Part(text=query)]),
    ):
        if isinstance(event, AgentCancelledEvent):
            cancelled = True
            print(f"\n❌ Run was cancelled: {event.error_message}")
            continue
        if on_event is not None:
            await on_event(event)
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

    if not saw_partial and final_text:
        print("".join(final_text), end="", flush=True)
    print()
    return cancelled


async def _cancel_when_triggered(
    runner: Runner,
    session_id: str,
    trigger: asyncio.Event,
    label: str,
) -> bool:
    """Wait for the trigger, request cancellation and report the outcome."""

    try:
        await asyncio.wait_for(trigger.wait(), timeout=TRIGGER_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        print(f"\n⚠️  Trigger '{label}' was not reached within {TRIGGER_TIMEOUT_SECONDS}s")
        return False

    print(f"\n⏸️  Requesting cancellation ({label})...")
    confirmed = await runner.cancel_run_async(
        user_id=USER_ID,
        session_id=session_id,
        timeout=CANCEL_WAIT_SECONDS,
    )
    print(f"✓ Cancellation confirmed: {confirmed}")
    return confirmed


async def scenario_cancel_during_streaming(runner: Runner, session_service: InMemorySessionService,
                                           session_id: str) -> None:
    """Scenario 1: cancel while DSH is streaming the answer."""

    print("\n📋 Scenario 1: cancel during streaming")
    print("-" * 80)

    trigger = asyncio.Event()
    deltas = 0

    async def on_event(event) -> None:
        nonlocal deltas
        if not event.partial or not event.content or not event.content.parts:
            return
        if not any(part.text and not part.thought for part in event.content.parts):
            return
        deltas += 1
        if deltas == 10:
            trigger.set()

    task = asyncio.create_task(run_query(runner, session_id, STREAM_QUERY, on_event))
    await _cancel_when_triggered(runner, session_id, trigger, "10 streaming deltas")
    cancelled = await task

    print(f"💡 Cancelled: {cancelled}; partial text above was kept in the session")
    await _print_snapshot(session_service, session_id)


async def scenario_cancel_during_tool(runner: Runner, session_service: InMemorySessionService, session_id: str) -> None:
    """Scenario 2: cancel while the slow sleep tool is running.

    DSHAgent checks the cancel signal once per frame, and a running tool
    produces no frames, so the request reaches DSH after the tool returns.
    """

    print("\n📋 Scenario 2: cancel during tool execution")
    print("-" * 80)

    trigger = asyncio.Event()

    async def on_event(event) -> None:
        if not event.content or not event.content.parts:
            return
        for part in event.content.parts:
            if part.function_call and part.function_call.name == "sleep":
                trigger.set()

    task = asyncio.create_task(run_query(runner, session_id, TOOL_QUERY, on_event))
    await _cancel_when_triggered(runner, session_id, trigger, "sleep tool call")
    cancelled = await task

    print(f"💡 Cancelled: {cancelled}; the tool ran to completion, then the turn was aborted")
    await _print_snapshot(session_service, session_id)


async def scenario_follow_up(runner: Runner, session_service: InMemorySessionService, session_id: str) -> None:
    """Scenario 3: the session still works and remembers the aborted turns."""

    print("\n📋 Scenario 3: follow-up after cancellation")
    print("-" * 80)

    cancelled = await run_query(runner, session_id, FOLLOW_UP_QUERY)
    print(f"💡 Cancelled: {cancelled}; the DSH history kept both aborted turns")
    await _print_snapshot(session_service, session_id)


async def run_dsh_cancel_demo() -> None:
    """Run the three scenarios against one DSHAgent and one session."""

    from agent.agent import root_agent

    await root_agent.init()
    session_service = InMemorySessionService()
    try:
        session_id = str(uuid.uuid4())
        await session_service.create_session(app_name=APP_NAME, user_id=USER_ID, session_id=session_id)

        print(f"🆔 Session ID: {session_id[:8]}...")
        scenarios = (
            scenario_cancel_during_streaming,
            scenario_cancel_during_tool,
            scenario_follow_up,
        )
        for scenario in scenarios:
            runner = Runner(
                app_name=APP_NAME,
                agent=root_agent,
                session_service=session_service,
                close_session_service_on_close=False,
            )
            try:
                await scenario(runner, session_service, session_id)
            finally:
                await runner.close()
    finally:
        await session_service.close()
        await root_agent.destroy()


if __name__ == "__main__":
    asyncio.run(run_dsh_cancel_demo())
