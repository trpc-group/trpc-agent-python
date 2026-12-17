# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

import asyncio
import base64
import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import trpc_agent_sdk.plugins.dsh._agent as agent_module
from trpc_agent_sdk.cancel import SessionKey
from trpc_agent_sdk.cancel import get_cancel_event
from trpc_agent_sdk.configs import RunConfig
from trpc_agent_sdk.events import AgentCancelledEvent
from trpc_agent_sdk.exceptions import RunCancelledException
from trpc_agent_sdk.models import LlmRequest
from trpc_agent_sdk.models import LlmResponse
from trpc_agent_sdk.plugins.dsh import DSHAgent
from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI
from trpc_agent_sdk.plugins.dsh import DSHRunInput
from trpc_agent_sdk.plugins.dsh import DSHRunModel
from trpc_agent_sdk.plugins.dsh._agent import _EventConverter
from trpc_agent_sdk.plugins.dsh._protocol import DeltaFrame
from trpc_agent_sdk.plugins.dsh._protocol import EventFrame
from trpc_agent_sdk.plugins.dsh._protocol import StatusFrame
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_DSH_SESSION_KEY
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.tools import BaseTool
from trpc_agent_sdk.types import Blob
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import FileData
from trpc_agent_sdk.types import Part


class _FakeRuntime:

    def __init__(self):
        self.initialized = False
        self.requests = []
        self.turn = 0
        self.runtime_cwd = Path.cwd()
        self.final_jsonl = ""
        self.cancels = []
        self.cancel_result = True
        self.steers = []
        self.steer_accepted = True

    async def init(self):
        self.initialized = True

    async def destroy(self):
        self.initialized = False

    def _create_jsonl(self, run_input):
        header = {
            "type": "session",
            "version": 4,
            "id": run_input.session_id,
            "createdAt": 1,
            "isSeeded": False,
            "delegationDepth": 0,
        }
        if run_input.cwd:
            header["cwd"] = run_input.cwd
        return json.dumps(header) + "\n"

    async def run(self, run_input):
        self.requests.append(run_input)
        self.turn += 1
        text = "first" if self.turn == 1 else "second"
        base = run_input.jsonl or self._create_jsonl(run_input)
        next_seq = max(0, len([line for line in base.splitlines() if line.strip()]) - 1)
        event = {
            "type": "assistant/message",
            "seq": next_seq,
            "data": {
                "message": {
                    "content": [{
                        "type": "text",
                        "text": text
                    }]
                }
            },
        }
        self.final_jsonl = base + json.dumps(event, separators=(",", ":")) + "\n"

        yield DeltaFrame(kind="text", text=text)
        yield EventFrame(
            event_type=event["type"],
            data=event["data"],
        )
        yield StatusFrame(status="idle")

    async def get_jsonl(self, session_id):
        return self.final_jsonl

    async def cancel(self, session_id):
        self.cancels.append(session_id)
        return self.cancel_result

    async def steer(self, session_id, content_blocks):
        self.steers.append((session_id, content_blocks))
        return self.steer_accepted


class _FailingRuntime(_FakeRuntime):

    async def run(self, run_input):
        self.requests.append(run_input)
        yield DeltaFrame(kind="text", text="partial")
        raise RuntimeError("turn failed")


class _CancellableRuntime(_FakeRuntime):
    """Holds the turn open until the test releases the next frame."""

    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()

    async def run(self, run_input):
        self.requests.append(run_input)
        base = run_input.jsonl or self._create_jsonl(run_input)
        self.final_jsonl = base + json.dumps(
            {
                "type": "turn/end",
                "seq": 0,
                "data": {
                    "reason": {
                        "kind": "aborted",
                        "reason": {
                            "kind": "user"
                        }
                    }
                },
            },
            separators=(",", ":")) + "\n"

        yield DeltaFrame(kind="text", text="partial")
        await self.release.wait()
        yield StatusFrame(status="idle")


class _SteerableRuntime(_FakeRuntime):
    """Holds the turn open until the test releases the next frame."""

    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()

    async def run(self, run_input):
        self.requests.append(run_input)
        self.final_jsonl = run_input.jsonl or self._create_jsonl(run_input)

        yield DeltaFrame(kind="text", text="a")
        await self.release.wait()
        yield DeltaFrame(kind="text", text="b")
        yield StatusFrame(status="idle")


class _IdleOnlyRuntime(_FakeRuntime):
    """Ends the turn without any frame the steering checkpoint could read."""

    async def run(self, run_input):
        self.requests.append(run_input)
        self.final_jsonl = run_input.jsonl or self._create_jsonl(run_input)

        yield StatusFrame(status="idle")


def _text(text: str) -> Content:
    return Content(parts=[Part(text=text)])


def _dsh_conf(tmp_path, **model_fields):
    """Build a test DSHConfig with one OpenAI-compatible provider by default."""

    provider = model_fields.pop("provider", "openai")
    model_name = model_fields.pop("model", "test-model")
    api = model_fields.pop("api", DSHProviderAPI.OPENAI_COMPLETIONS)
    base_url = model_fields.pop("base_url", "http://gateway")
    api_key = model_fields.pop("api_key", None)
    model_kwargs = {key: value for key, value in model_fields.items() if key in ("max_tokens", "reasoning_effort")}
    return DSHConfig(
        profile="test",
        dsh_home=str(tmp_path),
        model=DSHModelProvider(
            provider=provider,
            api=api,
            base_url=base_url,
            models=[DSHModel(id=model_name, **model_kwargs)],
            api_key=api_key,
        ),
    )


def _agent() -> DSHAgent:
    return DSHAgent(
        name="dsh_agent",
        dsh_conf=DSHConfig(profile="test", dsh_home="/tmp"),
    )


def _partial_text(events):
    chunks = []
    for event in events:
        if not event.partial or not event.content or not event.content.parts:
            continue
        for part in event.content.parts:
            if part.text and not part.thought:
                chunks.append(part.text)
    return "".join(chunks)


async def _run_turn(agent, new_message, session_service, session_id, run_config=None):
    runner = Runner(app_name="demo", agent=agent, session_service=session_service)
    kwargs = {}
    if run_config is not None:
        kwargs["run_config"] = run_config
    events = [
        event async for event in runner.run_async(
            user_id="u1",
            session_id=session_id,
            new_message=new_message,
            **kwargs,
        )
    ]
    session = await session_service.get_session(app_name="demo", user_id="u1", session_id=session_id)
    return events, session


async def _run_single_turn(agent, new_message, run_config=None):
    session_service = InMemorySessionService()
    session_id = str(uuid.uuid4())
    await session_service.create_session(
        app_name="demo",
        user_id="u1",
        session_id=session_id,
    )
    return await _run_turn(agent, new_message, session_service, session_id, run_config)


def test_default_content_blocks_convert_text_image_and_file():
    image = b"\x89PNG\r\n\x1a\n"
    file = b"%PDF-1.4\n"
    message = Content(parts=[
        Part(text="describe"),
        Part(inline_data=Blob(data=image, mime_type="image/png")),
        Part(inline_data=Blob(data=file, mime_type="application/pdf")),
    ])

    blocks = _agent()._default_content_blocks(message)

    assert blocks[0] == {"type": "text", "text": "describe"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["mimeType"] == "image/png"
    assert base64.b64decode(blocks[1]["data"]) == image
    assert blocks[2]["type"] == "file"
    assert base64.b64decode(blocks[2]["data"]) == file


def test_default_content_blocks_use_part_name():
    message = Content(parts=[
        Part(
            inline_data=Blob(data=b"%PDF-1.4\n", mime_type="application/pdf"),
            part_metadata={"name": "report.pdf"},
        ),
    ])

    blocks = _agent()._default_content_blocks(message)
    assert blocks[0]["name"] == "report.pdf"


def _warning_messages(monkeypatch):
    messages = []

    def warning(format_str, *args, **kwargs):
        messages.append(format_str % args if args else format_str)

    monkeypatch.setattr(agent_module.logger, "warning", warning)
    return messages


def test_file_data_data_uri_is_converted():
    message = Content(parts=[
        Part(file_data=FileData(
            file_uri="data:application/pdf;base64,JVBERi0=",
            mime_type="application/pdf",
            display_name="report.pdf",
        )),
    ])

    blocks = _agent()._default_content_blocks(message)

    assert blocks == [{
        "type": "file",
        "data": "JVBERi0=",
        "name": "report.pdf",
    }]


def test_file_data_image_uri_is_converted():
    message = Content(parts=[
        Part(file_data=FileData(
            file_uri="data:image/png;base64,iVBORw0KGgo=",
            mime_type="image/png",
            display_name="cat.png",
        )),
    ])

    blocks = _agent()._default_content_blocks(message)

    assert blocks == [{
        "type": "image",
        "data": "iVBORw0KGgo=",
        "mimeType": "image/png",
        "name": "cat.png",
    }]


def test_file_data_unsupported_uri_is_dropped_with_warning(monkeypatch):
    warnings = _warning_messages(monkeypatch)
    message = Content(parts=[
        Part(text="summarize"),
        Part(file_data=FileData(
            file_uri="file:///tmp/report.pdf",
            mime_type="application/pdf",
        )),
    ])

    blocks = _agent()._default_content_blocks(message)

    assert blocks == [{"type": "text", "text": "summarize"}]
    assert any("unsupported URI scheme" in message for message in warnings)
    assert any("'file'" in message for message in warnings)


def test_file_data_malformed_data_uri_is_dropped_with_warning(monkeypatch):
    warnings = _warning_messages(monkeypatch)
    message = Content(parts=[
        Part(file_data=FileData(file_uri="data:application/pdf,JVBERi0=")),
    ])

    assert _agent()._default_content_blocks(message) == []
    assert any("expected data:<mime>;base64,<payload>" in message for message in warnings)


def test_file_data_invalid_base64_is_dropped_with_warning(monkeypatch):
    warnings = _warning_messages(monkeypatch)
    message = Content(parts=[
        Part(file_data=FileData(file_uri="data:application/pdf;base64,%%%")),
    ])

    assert _agent()._default_content_blocks(message) == []
    assert any("not valid base64" in message for message in warnings)


def test_file_data_wrapped_base64_is_converted():
    payload = base64.encodebytes(b"%PDF-1.4\n" * 20).decode("ascii")
    message = Content(parts=[
        Part(file_data=FileData(
            file_uri=f"data:application/pdf;base64,{payload}",
            mime_type="application/pdf",
            display_name="report.pdf",
        )),
    ])

    blocks = _agent()._default_content_blocks(message)

    assert blocks[0]["type"] == "file"
    assert base64.b64decode(blocks[0]["data"]) == b"%PDF-1.4\n" * 20


def test_file_data_percent_encoded_base64_is_converted():
    message = Content(parts=[
        Part(file_data=FileData(file_uri="data:image/png;base64,iVBORw0KGgo%3D%0A")),
    ])

    blocks = _agent()._default_content_blocks(message)

    assert blocks == [{
        "type": "image",
        "data": "iVBORw0KGgo=",
        "mimeType": "image/png",
    }]


def test_file_data_mime_conflict_is_dropped_with_warning(monkeypatch):
    warnings = _warning_messages(monkeypatch)
    message = Content(parts=[
        Part(file_data=FileData(
            file_uri="data:image/png;base64,iVBORw0KGgo=",
            mime_type="application/pdf",
        )),
    ])

    assert _agent()._default_content_blocks(message) == []
    assert any("conflicts" in message for message in warnings)


def _valid_run_input(**overrides):
    values = {
        "session_id": "s1",
        "content_blocks": [{
            "type": "text",
            "text": "hi"
        }],
    }
    values.update(overrides)
    return DSHRunInput(**values)


@pytest.mark.parametrize("overrides, match", [
    ({
        "session_id": ""
    }, "session_id"),
    ({
        "session_id": 123
    }, "session_id"),
    ({
        "content_blocks": []
    }, "content_blocks"),
    ({
        "content_blocks": "not-a-list"
    }, "content_blocks"),
    ({
        "jsonl": 123
    }, "jsonl"),
    ({
        "cwd": ""
    }, "cwd"),
    ({
        "cwd": 123
    }, "cwd"),
    ({
        "meta": "not-a-dict"
    }, "meta"),
])
def test_validate_run_input_rejects_invalid_fields(overrides, match):
    with pytest.raises((TypeError, ValueError), match=match):
        _agent()._validate_run_input(_valid_run_input(**overrides))


def test_validate_run_input_rejects_invalid_model_selection(tmp_path):
    agent = DSHAgent(name="dsh_agent", dsh_conf=_dsh_conf(tmp_path))

    with pytest.raises(TypeError, match="DSHRunInput.model"):
        agent._validate_run_input(_valid_run_input(model="not-a-model"))

    with pytest.raises(ValueError, match="unknown DSH provider"):
        agent._validate_run_input(_valid_run_input(model=DSHRunModel(provider="missing", model="test-model")))

    with pytest.raises(ValueError, match="not configured for provider"):
        agent._validate_run_input(_valid_run_input(model=DSHRunModel(provider="openai", model="missing")))

    agent._validate_run_input(_valid_run_input(model=DSHRunModel(provider="openai", model="test-model")))


def test_validate_run_input_rejects_empty_model_fields(tmp_path):
    agent = DSHAgent(name="dsh_agent", dsh_conf=_dsh_conf(tmp_path))
    model = DSHRunModel(provider="openai", model="test-model")
    model.provider = "   "
    with pytest.raises(ValueError, match="provider"):
        agent._validate_run_input(_valid_run_input(model=model))

    model = DSHRunModel(provider="openai", model="test-model")
    model.model = "   "
    with pytest.raises(ValueError, match="model"):
        agent._validate_run_input(_valid_run_input(model=model))


def test_validate_run_input_allows_profile_managed_model(tmp_path):
    agent = DSHAgent(
        name="dsh_agent",
        dsh_conf=DSHConfig(profile="test", dsh_home=str(tmp_path)),
    )
    agent._validate_run_input(_valid_run_input(model=DSHRunModel(provider="profile-provider", model="profile-model")))


def test_two_turns_persist_jsonl_and_meta(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, base_url="http://localhost", api_key="key"),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        session_service = InMemorySessionService()
        session_id = "s1"
        await session_service.create_session(
            app_name="demo",
            user_id="u1",
            session_id=session_id,
        )

        first_events, session = await _run_turn(agent, _text("first question"), session_service, session_id)
        assert _partial_text(first_events) == "first"
        assert TRPC_DSH_SESSION_KEY in session.state
        assert '"text":"first"' in session.state[TRPC_DSH_SESSION_KEY]
        assert runtime.requests[0].jsonl == ""
        assert runtime.requests[0].cwd == str(runtime.runtime_cwd)

        second_events, session = await _run_turn(
            agent,
            _text("second question"),
            session_service,
            session_id,
            run_config=RunConfig(custom_data={"tenant_id": "tenant-a"}),
        )
        assert _partial_text(second_events) == "second"
        assert len(runtime.requests) == 2
        assert runtime.requests[1].jsonl is not None
        assert runtime.requests[1].jsonl != ""
        assert '"text":"first"' in runtime.requests[1].jsonl
        assert runtime.requests[1].meta == {"tenant_id": "tenant-a"}

        assert '"text":"first"' in session.state[TRPC_DSH_SESSION_KEY]
        assert '"text":"second"' in session.state[TRPC_DSH_SESSION_KEY]

    asyncio.run(scenario())


def test_runtime_error_persists_jsonl(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, base_url="http://localhost", api_key="key"),
        )
        runtime = _FailingRuntime()
        runtime.final_jsonl = '{"type":"session","version":4,"id":"s1"}\n'
        agent._runtime = runtime
        await agent.init()

        events = []
        with pytest.raises(RuntimeError, match="turn failed"):
            async for event in agent._run_async_impl(_PrepareContext()):
                events.append(event)

        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_cancel_signal_requests_cancel_and_persists_jsonl(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, base_url="http://localhost", api_key="key"),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        cancel_event = asyncio.Event()
        cancel_event.set()
        events = []
        with pytest.raises(RunCancelledException, match="was cancelled"):
            async for event in agent._run_async_impl(_PrepareContext(cancel_event=cancel_event)):
                events.append(event)

        # The first frame after the signal carries the request to DSH; the
        # turn then runs to idle and the snapshot is persisted before the
        # exception escapes.
        assert runtime.cancels == ["session:demo:u1:s1"]
        assert _partial_text(events) == "first"
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_result", [False, None], ids=["accepted-false", "request-failed"])
def test_cancel_not_accepted_completes_normally(tmp_path, cancel_result):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        runtime.cancel_result = cancel_result
        agent._runtime = runtime

        cancel_event = asyncio.Event()
        cancel_event.set()
        events = [event async for event in agent._run_async_impl(_PrepareContext(cancel_event=cancel_event))]

        # The request is still sent once, but a settled or failed cancel does
        # not mark the completed turn as cancelled.
        assert runtime.cancels == ["session:demo:u1:s1"]
        assert _partial_text(events) == "first"
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_turn_without_cancel_signal_completes_normally(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime

        events = [event async for event in agent._run_async_impl(_PrepareContext(cancel_event=asyncio.Event()))]

        assert runtime.cancels == []
        assert _partial_text(events) == "first"
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_events_are_reported_to_custom_telemetry_reporters(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        agent._runtime = _FakeRuntime()
        ctx = _PrepareContext(cancel_event=asyncio.Event())

        with patch.object(agent_module, "CustomTraceReporter") as trace_reporter_cls, \
                patch.object(agent_module, "CustomMetricsReporter") as metrics_reporter_cls:
            trace_reporter = trace_reporter_cls.return_value
            metrics_reporter = metrics_reporter_cls.return_value
            events = [event async for event in agent._run_async_impl(ctx)]

        trace_reporter_cls.assert_called_once_with(
            agent_name="dsh_agent",
            model_prefix="dsh",
            tool_description_prefix="DSH tool",
        )
        metrics_reporter_cls.assert_called_once_with(agent_name="dsh_agent", model_prefix="dsh")
        reported = [call.args[1] for call in trace_reporter.trace_event.call_args_list]
        assert reported == events[:2]
        assert [call.args[1] for call in metrics_reporter.report_event.call_args_list] == events[:2]

    asyncio.run(scenario())


def test_entry_checkpoint_raises_before_prompt(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime

        with pytest.raises(RunCancelledException, match="was cancelled"):
            async for _ in agent._run_async_impl(_PrepareContext(cancelled=True)):
                pass

        assert runtime.requests == []
        assert runtime.cancels == []

    asyncio.run(scenario())


def test_runner_cancel_run_persists_jsonl_and_yields_cancelled_event(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, base_url="http://localhost", api_key="key"),
        )
        runtime = _CancellableRuntime()
        agent._runtime = runtime
        await agent.init()

        session_service = InMemorySessionService()
        session_id = "s1"
        await session_service.create_session(
            app_name="demo",
            user_id="u1",
            session_id=session_id,
        )
        runner = Runner(app_name="demo", agent=agent, session_service=session_service)

        first_event = asyncio.Event()
        events = []

        async def consume():
            async for event in runner.run_async(
                    user_id="u1",
                    session_id=session_id,
                    new_message=_text("long question"),
            ):
                events.append(event)
                first_event.set()

        task = asyncio.create_task(consume())
        await first_event.wait()
        cancel_event = await get_cancel_event(SessionKey(app_name="demo", user_id="u1", session_id=session_id))
        assert cancel_event is not None
        cancel_task = asyncio.create_task(runner.cancel_run_async(user_id="u1", session_id=session_id, timeout=5.0))
        # Wait until cancel_run_async has set the cancel event, then let the
        # next frame arrive so the agent reaches its cancellation checkpoint.
        await asyncio.wait_for(cancel_event.wait(), timeout=1.0)
        runtime.release.set()

        confirmed = await cancel_task
        await task

        assert confirmed is True
        assert runtime.cancels == ["session:demo:u1:s1"]
        assert isinstance(events[-1], AgentCancelledEvent)
        assert _partial_text(events) == "partial"

        session = await session_service.get_session(app_name="demo", user_id="u1", session_id=session_id)
        assert '"kind":"aborted"' in session.state[TRPC_DSH_SESSION_KEY]

    asyncio.run(scenario())


def _hidden_steering_events(events):
    return [event for event in events if event.author == "user" and not event.visible]


def test_steering_is_sent_to_runtime_and_recorded_as_hidden_event(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime

        events = [event async for event in agent._run_async_impl(_PrepareContext(steering=_text("also check Beijing")))]

        assert len(runtime.steers) == 1
        session_id, blocks = runtime.steers[0]
        assert session_id == "session:demo:u1:s1"
        texts = [block["text"] for block in blocks]
        assert texts[0].startswith("[USER STEERING")
        assert texts[1] == "also check Beijing"
        assert texts[-1] == "[/USER STEERING]"

        steering_events = _hidden_steering_events(events)
        assert len(steering_events) == 1
        assert steering_events[0].content.parts[1].text == "also check Beijing"
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_invalid_steering_inline_data_is_dropped(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime

        content = Content(
            role="user",
            parts=[Part(inline_data=Blob(mime_type="image/png", data=b""))],
        )
        ctx = _PrepareContext(steering=content)
        events = [event async for event in agent._run_async_impl(ctx)]

        assert runtime.steers == []
        assert ctx.steering is None
        assert _hidden_steering_events(events) == []
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_steering_with_only_unsupported_file_is_dropped(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime

        content = Content(
            role="user",
            parts=[
                Part(file_data=FileData(
                    file_uri="file:///tmp/a.pdf",
                    mime_type="application/pdf",
                )),
            ],
        )
        ctx = _PrepareContext(steering=content)
        events = [event async for event in agent._run_async_impl(ctx)]

        assert runtime.steers == []
        assert ctx.steering is None
        assert _hidden_steering_events(events) == []
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_steering_not_accepted_is_not_recorded(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        runtime.steer_accepted = False
        agent._runtime = runtime

        events = [event async for event in agent._run_async_impl(_PrepareContext(steering=_text("also check Beijing")))]

        assert len(runtime.steers) == 1
        assert _hidden_steering_events(events) == []

    asyncio.run(scenario())


def test_cancel_wins_over_steering(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime

        cancel_event = asyncio.Event()
        cancel_event.set()
        ctx = _PrepareContext(cancel_event=cancel_event, steering=_text("also check Beijing"))
        with pytest.raises(RunCancelledException, match="was cancelled"):
            async for _ in agent._run_async_impl(ctx):
                pass

        assert runtime.cancels == ["session:demo:u1:s1"]
        assert runtime.steers == []
        assert ctx.steering is not None

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_result", [False, None], ids=["accepted-false", "request-failed"])
def test_cancel_request_without_acceptance_drops_steering(tmp_path, cancel_result):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        runtime.cancel_result = cancel_result
        agent._runtime = runtime

        cancel_event = asyncio.Event()
        cancel_event.set()
        ctx = _PrepareContext(cancel_event=cancel_event, steering=_text("also check Beijing"))
        events = [event async for event in agent._run_async_impl(ctx)]

        assert runtime.cancels == ["session:demo:u1:s1"]
        assert runtime.steers == []
        assert ctx.steering is not None
        assert _hidden_steering_events(events) == []
        assert events[-1].actions.state_delta[TRPC_DSH_SESSION_KEY] == runtime.final_jsonl

    asyncio.run(scenario())


def test_steering_after_idle_is_not_consumed(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _IdleOnlyRuntime()
        agent._runtime = runtime

        ctx = _PrepareContext(steering=_text("too late"))
        events = [event async for event in agent._run_async_impl(ctx)]

        assert runtime.steers == []
        assert ctx.steering is not None
        assert _hidden_steering_events(events) == []

    asyncio.run(scenario())


def test_runner_send_steering_reaches_runtime(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, base_url="http://localhost", api_key="key"),
        )
        runtime = _SteerableRuntime()
        agent._runtime = runtime
        await agent.init()

        session_service = InMemorySessionService()
        session_id = "s1"
        await session_service.create_session(
            app_name="demo",
            user_id="u1",
            session_id=session_id,
        )
        runner = Runner(app_name="demo", agent=agent, session_service=session_service)

        first_event = asyncio.Event()
        events = []

        async def consume():
            async for event in runner.run_async(
                    user_id="u1",
                    session_id=session_id,
                    new_message=_text("weather"),
            ):
                events.append(event)
                first_event.set()

        task = asyncio.create_task(consume())
        await first_event.wait()
        status = await runner.send_steering(
            user_id="u1",
            session_id=session_id,
            content=_text("also check Beijing"),
        )
        assert status.ok
        runtime.release.set()
        await task

        assert _partial_text(events) == "ab"
        assert len(runtime.steers) == 1
        assert runtime.steers[0][1][1]["text"] == "also check Beijing"

        # Runner persists the hidden event without yielding it to the client.
        assert _hidden_steering_events(events) == []
        session = await session_service.get_session(app_name="demo", user_id="u1", session_id=session_id)
        assert len(_hidden_steering_events(session.events)) == 1

    asyncio.run(scenario())


def test_inline_image_is_sent_to_runtime(tmp_path):

    async def scenario():
        image = b"\x89PNG\r\n\x1a\n"
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        message = Content(parts=[
            Part(text="describe"),
            Part(inline_data=Blob(data=image, mime_type="image/png")),
        ])
        await _run_single_turn(agent, message)

        blocks = runtime.requests[0].content_blocks
        assert blocks[0] == {"type": "text", "text": "describe"}
        assert blocks[1]["type"] == "image"
        assert base64.b64decode(blocks[1]["data"]) == image

    asyncio.run(scenario())


def test_model_none_lets_profile_choose(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=DSHConfig(profile="test", dsh_home=str(tmp_path)),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()
        assert agent.dsh_conf.model is None

        await _run_single_turn(agent, _text("question"))
        assert runtime.requests[0].content_blocks

    asyncio.run(scenario())


def test_custom_dsh_input_can_handle_file_data(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.content_blocks.append({
                "type": "file",
                "attachment": {
                    "attachmentId": "file-1",
                    "name": "report.pdf",
                    "bytes": 3,
                },
            })

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        message = Content(parts=[
            Part(file_data=FileData(file_uri="file:///tmp/report.pdf", mime_type="application/pdf")),
        ])
        await _run_single_turn(agent, message)

        block = runtime.requests[0].content_blocks[0]
        assert block["type"] == "file"
        assert block["attachment"]["name"] == "report.pdf"

    asyncio.run(scenario())


def test_custom_dsh_input_changes_cwd(tmp_path):

    async def scenario():
        session_cwd = tmp_path / "workspace"
        session_cwd.mkdir()

        async def custom_dsh_input(ctx, run_input):
            run_input.cwd = str(session_cwd)

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        _, session = await _run_single_turn(agent, _text("question"))
        assert runtime.requests[0].jsonl == ""
        assert runtime.requests[0].cwd == str(session_cwd)
        header = json.loads(session.state[TRPC_DSH_SESSION_KEY].splitlines()[0])
        assert header["cwd"] == str(session_cwd)

    asyncio.run(scenario())


def test_custom_dsh_input_can_replace_jsonl(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            header = {
                "type": "session",
                "version": 4,
                "id": run_input.session_id,
                "createdAt": 1,
                "isSeeded": False,
                "delegationDepth": 0,
            }
            seed = {"type": "session/end-seed", "seq": 0, "time": 1, "data": {}}
            run_input.jsonl = json.dumps(header) + "\n" + json.dumps(seed) + "\n"

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        _, session = await _run_single_turn(agent, _text("question"))
        request = runtime.requests[0]
        assert json.loads(request.jsonl.splitlines()[0])["version"] == 4
        assert json.loads(request.jsonl.splitlines()[0])["createdAt"] == 1
        assert TRPC_DSH_SESSION_KEY in session.state
        assert '"text":"first"' in session.state[TRPC_DSH_SESSION_KEY]

    asyncio.run(scenario())


def test_custom_dsh_input_modifies_run_input_in_place(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.meta["from_callback"] = True

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        agent._runtime = _FakeRuntime()

        run_input = await agent._prepare_run(_PrepareContext())
        assert run_input.meta["from_callback"] is True

    asyncio.run(scenario())


def test_custom_dsh_input_rejects_new_run_input(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            return DSHRunInput(
                session_id=run_input.session_id,
                content_blocks=run_input.content_blocks,
            )

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        agent._runtime = _FakeRuntime()

        with pytest.raises(TypeError, match="must modify run_input in place"):
            await agent._prepare_run(_PrepareContext())

    asyncio.run(scenario())


def test_custom_dsh_input_can_append_durable_block(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.content_blocks.append({
                "type": "image",
                "attachment": {
                    "attachmentId": "att-1",
                    "mediaType": "image/png",
                    "bytes": 3,
                    "width": 1,
                    "height": 1,
                },
            })

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        await _run_single_turn(agent, _text("question"))
        assert runtime.requests[0].content_blocks[1]["type"] == "image"
        assert runtime.requests[0].content_blocks[1]["attachment"]["attachmentId"] == "att-1"

    asyncio.run(scenario())


def test_default_model_is_resolved_into_prompt(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, model="test-model"),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        await _run_single_turn(agent, _text("question"))
        request = runtime.requests[0]
        assert request.to_params()["model"] == {
            "provider": "openai",
            "model": "test-model",
        }

    asyncio.run(scenario())


def test_custom_dsh_input_sets_per_turn_api_key(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.model.api_key = "user-secret"

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        await _run_single_turn(agent, _text("question"))
        request = runtime.requests[0]
        assert request.to_params()["model"] == {
            "provider": "openai",
            "model": "test-model",
            "apiKey": "user-secret",
        }
        assert "user-secret" not in str(request.meta)

    asyncio.run(scenario())


def test_custom_dsh_input_sets_provider_and_model(tmp_path):

    async def scenario():
        conf = DSHConfig(
            profile="test",
            dsh_home=str(tmp_path),
            model=[
                DSHModelProvider(
                    provider="team-gateway",
                    api=DSHProviderAPI.OPENAI_COMPLETIONS,
                    base_url="http://gateway",
                    models=[DSHModel(id="fast", default=True),
                            DSHModel(id="pro", reasoning_effort="high")],
                ),
                DSHModelProvider(
                    provider="anthropic-proxy",
                    api=DSHProviderAPI.ANTHROPIC_MESSAGES,
                    base_url="http://anthropic",
                    models=[DSHModel(id="claude-sonnet-4")],
                ),
            ],
        )

        async def custom_dsh_input(ctx, run_input):
            data = ctx.run_config.custom_data
            run_input.model = DSHRunModel(provider=data["provider"], model=data["model"])

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=conf,
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        run_config = RunConfig(custom_data={
            "provider": "anthropic-proxy",
            "model": "claude-sonnet-4",
            "tenant": "tenant-a",
        })
        ctx = _PrepareContext(run_config=run_config)
        run_input = await agent._prepare_run(ctx)
        params = run_input.to_params()
        assert params["model"] == {
            "provider": "anthropic-proxy",
            "model": "claude-sonnet-4",
        }
        assert params["meta"] == {
            "provider": "anthropic-proxy",
            "model": "claude-sonnet-4",
            "tenant": "tenant-a",
        }
        assert run_input.model.provider == "anthropic-proxy"
        assert run_input.model.model == "claude-sonnet-4"

    asyncio.run(scenario())


def test_custom_dsh_input_uses_reasoning_effort(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.model.model = "pro"
            run_input.model.reasoning_effort = "high"

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=DSHConfig(
                profile="test",
                dsh_home=str(tmp_path),
                model=DSHModelProvider(
                    provider="team-gateway",
                    api=DSHProviderAPI.OPENAI_COMPLETIONS,
                    base_url="http://gateway",
                    models=[DSHModel(id="fast", default=True),
                            DSHModel(id="pro", reasoning_effort="high")],
                ),
            ),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        run_input = await agent._prepare_run(_PrepareContext())
        params = run_input.to_params()
        assert params["model"] == {
            "provider": "team-gateway",
            "model": "pro",
            "reasoningEffort": "high",
        }

    asyncio.run(scenario())


def test_default_model_reasoning_effort_is_resolved_into_prompt(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(
                tmp_path,
                model="test-model",
                reasoning_effort="high",
            ),
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        await _run_single_turn(agent, _text("question"))
        assert runtime.requests[0].to_params()["model"] == {
            "provider": "openai",
            "model": "test-model",
            "reasoningEffort": "high",
        }

    asyncio.run(scenario())


def test_custom_dsh_input_model_switch_resolves_target_reasoning_effort(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.model.model = "pro"

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=DSHConfig(
                profile="test",
                dsh_home=str(tmp_path),
                model=DSHModelProvider(
                    provider="team-gateway",
                    api=DSHProviderAPI.OPENAI_COMPLETIONS,
                    base_url="http://gateway",
                    models=[
                        DSHModel(id="fast", default=True, reasoning_effort="low"),
                        DSHModel(id="pro", reasoning_effort="high"),
                    ],
                ),
            ),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        run_input = await agent._prepare_run(_PrepareContext())
        assert run_input.to_params()["model"] == {
            "provider": "team-gateway",
            "model": "pro",
            "reasoningEffort": "high",
        }

    asyncio.run(scenario())


def test_custom_dsh_input_reasoning_effort_override_wins(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.model.model = "pro"
            run_input.model.reasoning_effort = "low"

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=DSHConfig(
                profile="test",
                dsh_home=str(tmp_path),
                model=DSHModelProvider(
                    provider="team-gateway",
                    api=DSHProviderAPI.OPENAI_COMPLETIONS,
                    base_url="http://gateway",
                    models=[
                        DSHModel(id="fast", default=True, reasoning_effort="low"),
                        DSHModel(id="pro", reasoning_effort="high"),
                    ],
                ),
            ),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        run_input = await agent._prepare_run(_PrepareContext())
        assert run_input.to_params()["model"] == {
            "provider": "team-gateway",
            "model": "pro",
            "reasoningEffort": "low",
        }

    asyncio.run(scenario())


def test_custom_dsh_input_target_without_reasoning_effort_omits_field(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.model.model = "pro"

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=DSHConfig(
                profile="test",
                dsh_home=str(tmp_path),
                model=DSHModelProvider(
                    provider="team-gateway",
                    api=DSHProviderAPI.OPENAI_COMPLETIONS,
                    base_url="http://gateway",
                    models=[
                        DSHModel(id="fast", default=True, reasoning_effort="low"),
                        DSHModel(id="pro"),
                    ],
                ),
            ),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        run_input = await agent._prepare_run(_PrepareContext())
        assert run_input.to_params()["model"] == {
            "provider": "team-gateway",
            "model": "pro",
        }

    asyncio.run(scenario())


def test_custom_dsh_input_model_none_omits_model(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.model = None

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path, reasoning_effort="high"),
            custom_dsh_input=custom_dsh_input,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        run_input = await agent._prepare_run(_PrepareContext())
        assert "model" not in run_input.to_params()

    asyncio.run(scenario())


def _converter():
    return _EventConverter(
        invocation_id="inv-1",
        author="dsh_agent",
        branch=None,
    )


def _convert(frame):
    return _converter().convert(frame)


def _event_frame(event):
    return EventFrame(
        event_type=event["type"],
        data=event["data"],
    )


def test_text_delta_is_partial():
    event = _convert(DeltaFrame(kind="text", text="hello"))
    assert event is not None
    assert event.partial is True
    assert event.content.parts[0].text == "hello"
    assert not event.content.parts[0].thought


def test_reasoning_delta_is_thought():
    event = _convert(DeltaFrame(kind="reasoning", text="thinking"))
    assert event is not None
    assert event.partial is True
    assert event.content.parts[0].text == "thinking"
    assert event.content.parts[0].thought is True


def test_assistant_message_keeps_text_and_reasoning():
    event = _convert(
        _event_frame({
            "type": "assistant/message",
            "seq": 5,
            "data": {
                "message": {
                    "content": [
                        {
                            "type": "reasoning",
                            "text": "plan"
                        },
                        {
                            "type": "text",
                            "text": "answer"
                        },
                        {
                            "type": "tool-call",
                            "id": "c1",
                            "name": "lookup",
                            "arguments": "{}"
                        },
                    ],
                },
            },
        }))
    assert event is not None
    assert event.partial is False
    assert [part.text for part in event.content.parts if part.text] == ["plan", "answer"]
    assert event.content.parts[0].thought is True
    assert event.content.parts[2].function_call.id == "c1"


def test_assistant_message_converts_tool_calls():
    event = _convert(
        _event_frame({
            "type": "assistant/message",
            "seq": 1,
            "data": {
                "message": {
                    "content": [{
                        "type": "tool-call",
                        "id": "c1",
                        "name": "lookup",
                        "arguments": '{"key":"v"}'
                    }]
                },
            },
        }))
    assert event is not None
    function_call = event.content.parts[0].function_call
    assert function_call.id == "c1"
    assert function_call.name == "lookup"
    assert function_call.args == {"key": "v"}


def test_multiple_tool_calls_share_the_assistant_event():
    event = _convert(
        _event_frame({
            "type": "assistant/message",
            "data": {
                "message": {
                    "content": [
                        {
                            "type": "tool-call",
                            "id": "c1",
                            "name": "lookup",
                            "arguments": "{}"
                        },
                        {
                            "type": "tool-call",
                            "id": "c2",
                            "name": "fetch",
                            "arguments": '{"id":2}'
                        },
                    ]
                },
                "usage": {
                    "inputTokens": 10,
                    "outputTokens": 5,
                    "totalTokens": 15
                },
            },
        }))
    assert event is not None
    assert [part.function_call.id for part in event.content.parts] == ["c1", "c2"]
    assert [part.function_call.name for part in event.content.parts] == ["lookup", "fetch"]
    assert event.usage_metadata is not None
    assert event.usage_metadata.total_token_count == 15


def test_tool_call_frame_is_not_surfaced():
    converter = _converter()
    assert converter.convert(
        _event_frame({
            "type": "tool/call",
            "seq": 2,
            "data": {
                "callId": "c1",
                "name": "lookup",
                "arguments": '{"key":"v"}'
            },
        })) is None


def test_tool_result_uses_name_from_assistant_message():
    converter = _converter()
    converter.convert(
        _event_frame({
            "type": "assistant/message",
            "seq": 1,
            "data": {
                "message": {
                    "content": [{
                        "type": "tool-call",
                        "id": "c1",
                        "name": "lookup",
                        "arguments": "{}"
                    }]
                },
            },
        }))
    assert converter._call_names == {"c1": "lookup"}

    result = converter.convert(
        _event_frame({
            "type": "tool/result",
            "seq": 3,
            "data": {
                "message": {
                    "toolCallId": "c1",
                    "content": [{
                        "type": "text",
                        "text": "result text"
                    }],
                },
            },
        }))
    assert result is not None
    function_response = result.content.parts[0].function_response
    assert function_response.id == "c1"
    assert function_response.name == "lookup"
    assert function_response.response == {"result": "result text"}


def test_non_surface_events_are_ignored():
    assert _convert(_event_frame({"type": "turn/end", "seq": 9, "data": {}})) is None
    assert _convert(StatusFrame(status="idle")) is None


def test_assistant_message_carries_usage_and_interrupted():
    event = _convert(
        _event_frame({
            "type": "assistant/message",
            "data": {
                "message": {
                    "content": [{
                        "type": "text",
                        "text": "partial"
                    }],
                    "source": {
                        "kind": "model",
                        "provider": "openai",
                        "model": "m1"
                    },
                },
                "usage": {
                    "inputTokens": 2,
                    "outputTokens": 3,
                    "totalTokens": 5893,
                    "cacheReadTokens": 5888,
                },
                "interrupted": True,
            },
        }))
    assert event is not None
    assert event.interrupted is True
    usage = event.usage_metadata
    assert usage is not None
    assert usage.prompt_token_count == 5890
    assert usage.candidates_token_count == 3
    assert usage.total_token_count == 5893
    assert usage.cache_read_input_tokens == 5888


def test_custom_persistent_skips_session_state(tmp_path):

    async def scenario():
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_persistent=True,
        )
        runtime = _FakeRuntime()
        agent._runtime = runtime
        await agent.init()

        events, session = await _run_single_turn(agent, _text("first question"))
        assert _partial_text(events) == "first"
        assert TRPC_DSH_SESSION_KEY not in session.state
        assert runtime.requests[0].jsonl is None

    asyncio.run(scenario())


class _PrepareContext:

    def __init__(self, cancel_event=None, cancelled=False, steering=None, run_config=None):
        self.app_name = "demo"
        self.user_id = "u1"
        self.agent_name = "dsh_agent"
        self.agent = type("_Agent", (), {"name": "dsh_agent", "instruction": None})()
        self.user_content = _text("question")
        self.run_config = run_config
        self.session = type("_Session", (), {"id": "s1", "state": {}})()
        self.invocation_id = "inv-1"
        self.branch = None
        self.cancel_event = cancel_event
        self.cancelled = cancelled
        self.steering = steering

    async def raise_if_cancelled(self):
        if self.cancelled:
            raise RunCancelledException("Run for session s1 was cancelled")

    async def get_cancel_event(self):
        return self.cancel_event

    async def consume_steering(self):
        content, self.steering = self.steering, None
        return content


def test_custom_persistent_rejects_callback_jsonl(tmp_path):

    async def scenario():

        async def custom_dsh_input(ctx, run_input):
            run_input.jsonl = ""

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            custom_persistent=True,
            custom_dsh_input=custom_dsh_input,
        )
        agent._runtime = _FakeRuntime()

        with pytest.raises(ValueError, match="must not set jsonl"):
            await agent._prepare_run(_PrepareContext())

    asyncio.run(scenario())


def test_runtime_is_created_in_init_and_cleared_on_destroy(monkeypatch, tmp_path):

    class _Runtime:

        def __init__(self, dsh_conf, *, custom_persistent=False):
            self.dsh_conf = dsh_conf
            self.custom_persistent = custom_persistent
            self.initialized = False
            self.destroyed = False

        async def init(self):
            self.initialized = True

        async def destroy(self):
            self.destroyed = True

    monkeypatch.setattr(agent_module, "DSHRuntime", _Runtime)
    agent = DSHAgent(name="dsh_agent", dsh_conf=_dsh_conf(tmp_path))
    assert agent._runtime is None

    asyncio.run(agent.init())
    runtime = agent._runtime
    assert isinstance(runtime, _Runtime)
    assert runtime.initialized is True

    asyncio.run(agent.destroy())
    assert runtime.destroyed is True
    assert agent._runtime is None


def test_init_failure_clears_runtime(monkeypatch, tmp_path):

    class _Runtime:

        def __init__(self, dsh_conf, *, custom_persistent=False):
            pass

        async def init(self):
            raise RuntimeError("boom")

        async def destroy(self):
            pass

    monkeypatch.setattr(agent_module, "DSHRuntime", _Runtime)
    agent = DSHAgent(name="dsh_agent", dsh_conf=_dsh_conf(tmp_path))

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(agent.init())
    assert agent._runtime is None


class _FrameRuntime(_FakeRuntime):
    """Yield a fixed frame sequence for callback tests."""

    def __init__(self, frames):
        super().__init__()
        self.frames = frames

    async def run(self, run_input):
        self.requests.append(run_input)
        self.turn += 1
        self.final_jsonl = run_input.jsonl or self._create_jsonl(run_input)
        for frame in self.frames:
            yield frame


class _TwoTurnToolRuntime(_FakeRuntime):
    """Expose a tool call in turn one and its result in turn two."""

    def __init__(self, first_frames, *, fail_first=False):
        super().__init__()
        self.first_frames = first_frames
        self.fail_first = fail_first

    async def run(self, run_input):
        self.requests.append(run_input)
        self.turn += 1
        self.final_jsonl = run_input.jsonl or self._create_jsonl(run_input)
        if self.turn == 1:
            for frame in self.first_frames:
                yield frame
            if self.fail_first:
                raise RuntimeError("turn failed")
            yield StatusFrame(status="idle")
            return
        yield EventFrame(
            event_type="tool/result",
            data={
                "turn": 2,
                "step": 1,
                "message": {
                    "toolCallId": "c1",
                    "content": [{
                        "type": "text",
                        "text": "second result"
                    }],
                },
            },
        )
        yield StatusFrame(status="idle")


def _callback_frames():
    return [
        EventFrame(event_type="step/start", data={
            "turn": 1,
            "step": 1
        }),
        DeltaFrame(kind="reasoning", text="thinking"),
        DeltaFrame(kind="text", text="answer"),
        EventFrame(
            event_type="assistant/message",
            data={
                "turn": 1,
                "step": 1,
                "message": {
                    "content": [
                        {
                            "type": "reasoning",
                            "text": "plan"
                        },
                        {
                            "type": "text",
                            "text": "answer"
                        },
                        {
                            "type": "tool-call",
                            "id": "c1",
                            "name": "lookup",
                            "arguments": '{"city":"Beijing"}',
                        },
                    ],
                },
                "usage": {
                    "inputTokens": 10,
                    "outputTokens": 5,
                    "cacheReadTokens": 2,
                    "cacheWriteTokens": 1,
                    "totalTokens": 18,
                },
            },
        ),
        EventFrame(
            event_type="tool/call",
            data={
                "turn": 1,
                "step": 1,
                "callId": "c1",
                "name": "lookup",
                "arguments": '{"city":"Beijing"}',
            },
        ),
        EventFrame(
            event_type="tool/result",
            data={
                "turn": 1,
                "step": 1,
                "message": {
                    "toolCallId": "c1",
                    "content": [{
                        "type": "text",
                        "text": "Sunny"
                    }],
                },
                "meta": {
                    "source": "weather",
                    "rows": [1, 2],
                },
            },
        ),
        StatusFrame(status="idle"),
    ]


def test_callbacks_dispatch_in_event_order_with_existing_objects(tmp_path):

    async def scenario():
        order = []
        contexts = []
        model_requests = []
        model_responses = []
        before_tools = []
        after_tools = []

        async def before_model(ctx, llm_request):
            contexts.append(ctx)
            order.append("before_model")
            model_requests.append(llm_request)
            return LlmResponse(content=Content(parts=[Part(text="ignored")]))

        def after_model(ctx, llm_response):
            contexts.append(ctx)
            order.append("after_model")
            model_responses.append(llm_response)
            return LlmResponse(content=Content(parts=[Part(text="ignored")]))

        def before_tool_sync(ctx, tool, args, response):
            order.append("before_tool_sync")
            before_tools.append((tool, dict(args), response))
            return {"result": "ignored"}

        async def before_tool_async(ctx, tool, args, response):
            await asyncio.sleep(0)
            order.append("before_tool_async")
            before_tools.append((tool, dict(args), response))

        async def after_tool(ctx, tool, args, response):
            await asyncio.sleep(0)
            order.append("after_tool")
            after_tools.append((tool, dict(args), dict(response)))

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            before_model_callback=before_model,
            after_model_callback=after_model,
            before_tool_callback=[before_tool_sync, before_tool_async],
            after_tool_callback=after_tool,
        )
        runtime = _FrameRuntime(_callback_frames())
        agent._runtime = runtime
        ctx = _PrepareContext(cancel_event=asyncio.Event())

        events = [event async for event in agent._run_async_impl(ctx)]

        assert order == [
            "before_model",
            "after_model",
            "before_tool_sync",
            "before_tool_async",
            "after_tool",
        ]
        assert all(item is ctx for item in contexts)

        llm_request = model_requests[0]
        assert isinstance(llm_request, LlmRequest)
        assert llm_request.model is None
        assert llm_request.contents == []
        assert llm_request.config is None
        assert llm_request.tools_dict == {}

        assert len(model_responses) == 1
        llm_response = model_responses[0]
        assert isinstance(llm_response, LlmResponse)
        assert llm_response.partial is False
        assert not llm_response.interrupted
        parts = llm_response.content.parts
        assert [part.text for part in parts if part.text] == ["plan", "answer"]
        assert parts[0].thought is True
        function_call = parts[2].function_call
        assert function_call is not None
        assert (function_call.id, function_call.name) == ("c1", "lookup")
        assert function_call.args == {"city": "Beijing"}
        usage = llm_response.usage_metadata
        assert usage is not None
        assert (
            usage.prompt_token_count,
            usage.candidates_token_count,
            usage.total_token_count,
            usage.cache_read_input_tokens,
            usage.cache_creation_input_tokens,
        ) == (13, 5, 18, 2, 1)

        assert len(before_tools) == 2
        for tool, args, response in before_tools:
            assert isinstance(tool, BaseTool)
            assert tool.name == "lookup"
            assert tool.call_id == "c1"
            assert args == {"city": "Beijing"}
            assert response is None

        assert len(after_tools) == 1
        tool, args, response = after_tools[0]
        assert isinstance(tool, BaseTool)
        assert tool.name == "lookup"
        assert tool.call_id == "c1"
        assert args == {"city": "Beijing"}
        assert response == {"result": "Sunny"}

        # Callback return values are ignored: original events still surface.
        assert _partial_text(events) == "answer"
        responses = [
            part.function_response for event in events for part in (event.content.parts if event.content else [])
            if part.function_response
        ]
        assert len(responses) == 1
        assert responses[0].response == {"result": "Sunny"}

    asyncio.run(scenario())


def test_before_model_callback_runs_once_per_run(tmp_path):

    async def scenario():
        requests = []
        frames = [
            EventFrame(event_type="step/start", data={
                "turn": 1,
                "step": 1
            }),
            EventFrame(
                event_type="assistant/message",
                data={
                    "turn": 1,
                    "step": 1,
                    "message": {
                        "content": [{
                            "type": "text",
                            "text": "first"
                        }]
                    },
                },
            ),
            EventFrame(event_type="step/start", data={
                "turn": 1,
                "step": 2
            }),
            EventFrame(
                event_type="assistant/message",
                data={
                    "turn": 1,
                    "step": 2,
                    "message": {
                        "content": [{
                            "type": "text",
                            "text": "second"
                        }]
                    },
                },
            ),
            StatusFrame(status="idle"),
        ]
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            before_model_callback=lambda ctx, llm_request: requests.append(llm_request),
        )
        agent._runtime = _FrameRuntime(frames)

        [event async for event in agent._run_async_impl(_PrepareContext())]

        assert len(requests) == 1
        assert isinstance(requests[0], LlmRequest)
        assert requests[0].contents == []

    asyncio.run(scenario())


def test_callbacks_are_fail_open_and_logged(tmp_path, monkeypatch):

    async def scenario():
        warnings = _warning_messages(monkeypatch)
        order = []

        def sync_fail(ctx, *args):
            raise RuntimeError("sync boom")

        async def async_fail(ctx, *args):
            raise ValueError("async boom")

        def good(ctx, *args):
            order.append(len(args))

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            before_model_callback=[sync_fail, async_fail, good],
            after_model_callback=[sync_fail, async_fail, good],
            before_tool_callback=[sync_fail, good],
            after_tool_callback=[async_fail, good],
        )
        agent._runtime = _FrameRuntime(_callback_frames())
        events = [event async for event in agent._run_async_impl(_PrepareContext())]

        assert _partial_text(events) == "answer"
        assert order == [1, 1, 3, 3]
        warning_text = "\n".join(warnings)
        assert "before_model callback failed" in warning_text
        assert "after_model callback failed" in warning_text
        assert "before_tool callback failed" in warning_text
        assert "after_tool callback failed" in warning_text
        assert "sync boom" in warning_text
        assert "async boom" in warning_text

    asyncio.run(scenario())


def test_before_model_callback_waits_for_first_converted_event(tmp_path):

    async def scenario():
        calls = []
        frames = [
            EventFrame(event_type="step/start", data={
                "turn": 1,
                "step": 1
            }),
            EventFrame(
                event_type="assistant/attempt",
                data={
                    "turn": 1,
                    "step": 1,
                    "stream": [],
                },
            ),
            StatusFrame(status="idle"),
        ]
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            before_model_callback=lambda ctx, llm_request: calls.append(llm_request),
        )
        agent._runtime = _FrameRuntime(frames)

        [event async for event in agent._run_async_impl(_PrepareContext())]

        assert calls == []

    asyncio.run(scenario())


def test_callbacks_receive_converted_event_objects_directly(tmp_path):

    async def scenario():
        after_model_events = []
        before_tool_calls = []
        after_tool_parts = []

        def after_model(ctx, llm_response):
            after_model_events.append(llm_response)

        def before_tool(ctx, tool, args, response):
            before_tool_calls.append((tool.call_id, args))

        def after_tool(ctx, tool, args, response):
            after_tool_parts.append((tool.call_id, response))

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            after_model_callback=after_model,
            before_tool_callback=before_tool,
            after_tool_callback=after_tool,
        )
        agent._runtime = _FrameRuntime(_callback_frames())
        events = [event async for event in agent._run_async_impl(_PrepareContext())]

        assistant_event = next(event for event in events if event.get_function_calls())
        tool_result_event = next(event for event in events if event.get_function_responses())
        assert after_model_events == [assistant_event]
        assert after_model_events[0] is assistant_event
        assert before_tool_calls[0][0] == "c1"
        assert before_tool_calls[0][1] is assistant_event.get_function_calls()[0].args
        function_response = tool_result_event.get_function_responses()[0]
        assert after_tool_parts == [("c1", function_response.response)]
        assert after_tool_parts[0][1] is function_response.response

    asyncio.run(scenario())


def test_after_model_callback_not_fired_without_assistant_message(tmp_path):

    async def scenario():
        calls = []
        frames = [
            EventFrame(event_type="step/start", data={
                "turn": 1,
                "step": 1
            }),
            DeltaFrame(kind="text", text="partial"),
            EventFrame(
                event_type="assistant/attempt",
                data={
                    "turn": 1,
                    "step": 1,
                    "stream": [],
                },
            ),
            StatusFrame(status="idle"),
        ]
        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            before_model_callback=lambda ctx, llm_request: calls.append("before_model"),
            after_model_callback=lambda ctx, llm_response: calls.append("after_model"),
            before_tool_callback=lambda ctx, tool, args, response: calls.append("before_tool"),
            after_tool_callback=lambda ctx, tool, args, response: calls.append("after_tool"),
        )
        agent._runtime = _FrameRuntime(frames)

        [event async for event in agent._run_async_impl(_PrepareContext())]

        assert calls == ["before_model"]

    asyncio.run(scenario())


def test_after_tool_callback_without_before_tool_callback(tmp_path):

    async def scenario():
        snapshots = []

        def after_tool(ctx, tool, args, response):
            snapshots.append((tool.name, tool.call_id, dict(args), dict(response)))

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            after_tool_callback=after_tool,
        )
        agent._runtime = _FrameRuntime(_callback_frames())
        [event async for event in agent._run_async_impl(_PrepareContext())]

        assert snapshots == [("lookup", "c1", {"city": "Beijing"}, {"result": "Sunny"})]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["normal", "error", "cancel"])
def test_pending_tool_args_do_not_leak_between_runs(tmp_path, mode):

    async def scenario():
        snapshots = []

        def after_tool(ctx, tool, args, response):
            snapshots.append((tool.name, tool.call_id, dict(args), dict(response)))

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            after_tool_callback=after_tool,
        )
        first_frames = [
            EventFrame(
                event_type="assistant/message",
                data={
                    "turn": 1,
                    "step": 1,
                    "message": {
                        "content": [{
                            "type": "tool-call",
                            "id": "c1",
                            "name": "lookup",
                            "arguments": '{"city":"Beijing"}',
                        }],
                    },
                },
            )
        ]
        runtime = _TwoTurnToolRuntime(first_frames, fail_first=(mode == "error"))
        agent._runtime = runtime

        if mode == "normal":
            [event async for event in agent._run_async_impl(_PrepareContext(cancel_event=asyncio.Event()))]
        elif mode == "error":
            with pytest.raises(RuntimeError, match="turn failed"):
                async for _ in agent._run_async_impl(_PrepareContext(cancel_event=asyncio.Event())):
                    pass
        else:
            cancel_event = asyncio.Event()
            cancel_event.set()
            with pytest.raises(RunCancelledException, match="was cancelled"):
                async for _ in agent._run_async_impl(_PrepareContext(cancel_event=cancel_event)):
                    pass

        [event async for event in agent._run_async_impl(_PrepareContext(cancel_event=asyncio.Event()))]

        assert snapshots == [("tool", "c1", {}, {"result": "second result"})]

    asyncio.run(scenario())


def test_tool_callbacks_handle_malformed_and_error_events(tmp_path):

    async def scenario():
        snapshots = []
        frames = [
            EventFrame(
                event_type="assistant/message",
                data={
                    "turn": 1,
                    "step": 1,
                    "message": {
                        "content": [{
                            "type": "tool-call",
                            "id": "c2",
                            "name": "bad_args",
                            "arguments": "not-json",
                        }],
                    },
                },
            ),
            EventFrame(
                event_type="tool/result",
                data={
                    "turn": 1,
                    "step": 1,
                    "message": {
                        "toolCallId": "c2",
                        "content": [{
                            "type": "text",
                            "text": "failed"
                        }],
                        "isError": True,
                    },
                    "meta": "plain-meta",
                },
            ),
            EventFrame(event_type="tool/result", data={"message": {}}),
            StatusFrame(status="idle"),
        ]

        def before_tool(ctx, tool, args, response):
            snapshots.append(("before", tool.name, tool.call_id, dict(args), response))

        def after_tool(ctx, tool, args, response):
            snapshots.append(("after", tool.name, tool.call_id, dict(args), dict(response)))

        agent = DSHAgent(
            name="dsh_agent",
            dsh_conf=_dsh_conf(tmp_path),
            before_tool_callback=before_tool,
            after_tool_callback=after_tool,
        )
        agent._runtime = _FrameRuntime(frames)
        [event async for event in agent._run_async_impl(_PrepareContext())]

        assert snapshots == [
            ("before", "bad_args", "c2", {
                "raw": "not-json"
            }, None),
            ("after", "bad_args", "c2", {
                "raw": "not-json"
            }, {
                "result": "failed",
                "is_error": True
            }),
        ]

    asyncio.run(scenario())
