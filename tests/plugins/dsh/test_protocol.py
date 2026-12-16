# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

from trpc_agent_sdk.plugins.dsh import DSHRunInput
from trpc_agent_sdk.plugins.dsh import DSHRunModel
from trpc_agent_sdk.plugins.dsh._protocol import TRPC_DSH_SESSION_KEY
from trpc_agent_sdk.plugins.dsh._protocol import DeltaFrame
from trpc_agent_sdk.plugins.dsh._protocol import EventFrame
from trpc_agent_sdk.plugins.dsh._protocol import StatusFrame


def test_run_input_maps_directly_to_prompt_params():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
        cwd="/workspace/alice",
        jsonl='{"type":"session","version":4}\n',
        meta={"tenant": "a"},
    )
    assert run_input.to_params() == {
        "sessionId": "s1",
        "contentBlocks": [{
            "type": "text",
            "text": "hi"
        }],
        "cwd": "/workspace/alice",
        "jsonl": '{"type":"session","version":4}\n',
        "meta": {
            "tenant": "a"
        },
    }


def test_run_input_maps_selected_model_to_prompt_params():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
        model=DSHRunModel(provider="team-gateway", model="pro", reasoning_effort="high"),
    )
    assert run_input.to_params()["model"] == {
        "provider": "team-gateway",
        "model": "pro",
        "reasoningEffort": "high",
    }


def test_run_input_maps_per_turn_api_key_to_prompt_params():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
        model=DSHRunModel(provider="team-gateway", model="pro", api_key="secret"),
    )
    assert run_input.to_params()["model"] == {
        "provider": "team-gateway",
        "model": "pro",
        "apiKey": "secret",
    }


def test_run_input_omits_missing_cwd():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
        jsonl="",
    )
    assert "cwd" not in run_input.to_params()


def test_run_input_keeps_empty_jsonl_for_first_turn():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
        jsonl="",
    )
    assert run_input.to_params()["jsonl"] == ""


def test_run_input_omits_jsonl_for_user_managed_session():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
    )
    assert "jsonl" not in run_input.to_params()


def test_run_input_keeps_version_only_in_jsonl():
    run_input = DSHRunInput(
        session_id="s1",
        content_blocks=[{
            "type": "text",
            "text": "hi"
        }],
        jsonl='{"type":"session","version":4}\n',
    )
    params = run_input.to_params()
    assert params["jsonl"] == '{"type":"session","version":4}\n'
    assert "version" not in params


def test_session_state_key_is_stable():
    assert TRPC_DSH_SESSION_KEY == "_trpc_dsh_session"


def test_delta_frame_from_payload():
    frame = DeltaFrame.from_payload({
        "sessionId": "s1",
        "kind": "text",
        "text": "hello",
    })
    assert frame == DeltaFrame(kind="text", text="hello")


def test_delta_frame_ignores_unknown_kind():
    assert DeltaFrame.from_payload({"kind": "tool-call", "text": "x"}) is None
    assert DeltaFrame.from_payload({"kind": "text", "text": ""}) is None


def test_event_frame_from_payload():
    frame = EventFrame.from_payload({
        "sessionId": "s1",
        "event": {
            "type": "turn/end",
            "seq": 7,
            "time": 123,
            "data": {
                "reason": {
                    "kind": "done"
                }
            },
        },
    })
    assert frame == EventFrame(
        event_type="turn/end",
        data={"reason": {
            "kind": "done"
        }},
    )


def test_event_frame_normalizes_usage_with_cache_tokens():
    frame = EventFrame.from_payload({
        "event": {
            "type": "assistant/message",
            "data": {
                "usage": {
                    "inputTokens": 91,
                    "outputTokens": 45,
                    "totalTokens": 6024,
                    "cacheReadTokens": 5888,
                }
            },
        },
    })
    assert frame is not None
    usage = frame.usage_metadata()
    assert usage is not None
    assert usage.prompt_token_count == 5979
    assert usage.candidates_token_count == 45
    assert usage.total_token_count == 6024
    assert usage.cache_read_input_tokens == 5888
    assert usage.cache_creation_input_tokens is None


def test_event_frame_returns_no_usage_without_usage_payload():
    frame = EventFrame(event_type="assistant/message", data={})
    assert frame.usage_metadata() is None
    frame = EventFrame(event_type="assistant/message", data={"usage": {"inputTokens": 0}})
    assert frame.usage_metadata() is None


def test_event_frame_keeps_data_reference():
    data = {"reason": {"kind": "done"}}
    frame = EventFrame.from_payload({
        "event": {
            "type": "turn/end",
            "seq": 7,
            "data": data,
        },
    })
    assert frame is not None
    assert frame.data is data


def test_event_frame_rejects_invalid_payload():
    assert EventFrame.from_payload({}) is None
    assert EventFrame.from_payload({"event": {}}) is None
    assert EventFrame.from_payload({"event": {
        "type": "turn/end",
        "data": [],
    }}) is None


def test_status_frame_from_payload():
    assert StatusFrame.from_payload({"status": "idle"}) == StatusFrame(status="idle")
    assert StatusFrame.from_payload({"status": "running"}) == StatusFrame(status="running")
    assert StatusFrame.from_payload({"status": "unknown"}) is None
