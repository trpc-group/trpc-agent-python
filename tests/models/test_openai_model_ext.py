# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

import base64
import json
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from trpc_agent_sdk.agents.core._request_processor import RequestProcessor
from trpc_agent_sdk.events import Event
from trpc_agent_sdk.models import LlmRequest, OpenAIModel, TOOL_CALL_ARGUMENT_ERRORS
from trpc_agent_sdk.models._llm_response import LlmResponse
from trpc_agent_sdk.models._openai_model import (
    ApiParamsKey,
    FinishReason,
    ToolCall,
    ToolKey,
)
from trpc_agent_sdk.types import (
    Content,
    FinishReason as GenaiFinishReason,
    FunctionCall,
    FunctionDeclaration,
    FunctionResponse,
    GenerateContentConfig,
    HttpOptions,
    Part,
    Schema,
    ThinkingConfig,
    Tool,
    Type,
)


def _model(**kwargs):
    """Shortcut to create an OpenAIModel with minimal defaults."""
    kwargs.setdefault("model_name", "gpt-4")
    kwargs.setdefault("api_key", "test_key")
    return OpenAIModel(**kwargs)


def _request(contents, config=None, tools_dict=None, streaming_tool_names=None):
    """Shortcut to create an LlmRequest."""
    r = LlmRequest(contents=contents, config=config, tools_dict=tools_dict or {})
    if streaming_tool_names is not None:
        r.streaming_tool_names = streaming_tool_names
    return r


def _weather_tool():
    """Minimal native tool declaration for reasoning replay tests."""
    return Tool(function_declarations=[FunctionDeclaration(name="get_weather", description="Get weather")])


def _reasoning_history():
    """Two assistant turns: one that reasoned, one that answered without reasoning."""
    thought_part = Part.from_text(text="internal reasoning")
    thought_part.thought = True
    return [
        Content(parts=[thought_part, Part.from_text(text="visible answer")], role="model"),
        Content(parts=[Part.from_text(text="plain answer")], role="model"),
    ]


# ---------------------------------------------------------------------------
# _parse_finish_reason
# ---------------------------------------------------------------------------


class TestParseFinishReason:
    """Tests for _parse_finish_reason helper."""

    def test_stop(self):
        """Valid stop reason returns STOP."""
        model = _model()
        assert model._parse_finish_reason("stop") == FinishReason.STOP

    def test_length(self):
        """Valid length reason returns LENGTH."""
        model = _model()
        assert model._parse_finish_reason("length") == FinishReason.LENGTH

    def test_tool_calls(self):
        """Valid tool_calls reason returns TOOL_CALLS."""
        model = _model()
        assert model._parse_finish_reason("tool_calls") == FinishReason.TOOL_CALLS

    def test_unknown_reason_returns_error(self):
        """Unknown finish reason maps to ERROR."""
        model = _model()
        assert model._parse_finish_reason("unknown_xyz") == FinishReason.ERROR


# ---------------------------------------------------------------------------
# _verify_text_content_in_delta_response
# ---------------------------------------------------------------------------


class TestVerifyTextContentInDeltaResponse:
    """Tests for _verify_text_content_in_delta_response."""

    def test_content_present(self):
        """Returns True when delta has non-empty content."""
        model = _model()
        resp = {"choices": [{"delta": {"content": "hello"}}]}
        assert model._verify_text_content_in_delta_response(resp) is True

    def test_content_empty_string(self):
        """Returns False when delta content is empty string."""
        model = _model()
        resp = {"choices": [{"delta": {"content": ""}}]}
        assert model._verify_text_content_in_delta_response(resp) is False

    def test_content_none(self):
        """Returns False when delta content is None."""
        model = _model()
        resp = {"choices": [{"delta": {"content": None}}]}
        assert model._verify_text_content_in_delta_response(resp) is False

    def test_reasoning_content_present(self):
        """Returns True when reasoning_content exists."""
        model = _model()
        resp = {"choices": [{"delta": {"reasoning_content": "thinking..."}}]}
        assert model._verify_text_content_in_delta_response(resp) is True

    def test_choices_none(self):
        """Returns False when choices is None (DeepSeek edge case)."""
        model = _model()
        resp = {"choices": None}
        assert model._verify_text_content_in_delta_response(resp) is False

    def test_choices_empty_list(self):
        """Returns False when choices is empty list."""
        model = _model()
        resp = {"choices": []}
        assert model._verify_text_content_in_delta_response(resp) is False

    def test_delta_none(self):
        """Returns False when delta is None."""
        model = _model()
        resp = {"choices": [{"delta": None}]}
        assert model._verify_text_content_in_delta_response(resp) is False


# ---------------------------------------------------------------------------
# _is_thinking_event / _get_thinking_state
# ---------------------------------------------------------------------------


class TestThinkingEvent:
    """Tests for _is_thinking_event and _get_thinking_state."""

    def test_is_thinking_event_true(self):
        """Returns True for a thinking start event."""
        model = _model()
        resp = {"object": "stream_server.event", "event": {"name": "thinking", "state": 0}}
        assert model._is_thinking_event(resp) is True

    def test_is_thinking_event_false(self):
        """Returns False for a regular chunk."""
        model = _model()
        resp = {"object": "chat.completion.chunk", "event": {}}
        assert model._is_thinking_event(resp) is False

    def test_get_thinking_state_start(self):
        """State 0 means thinking started."""
        model = _model()
        resp = {"object": "stream_server.event", "event": {"name": "thinking", "state": 0}}
        assert model._get_thinking_state(resp) == 0

    def test_get_thinking_state_end(self):
        """State 2 means thinking ended."""
        model = _model()
        resp = {"object": "stream_server.event", "event": {"name": "thinking", "state": 2}}
        assert model._get_thinking_state(resp) == 2

    def test_get_thinking_state_non_thinking(self):
        """Returns -1 for non-thinking event."""
        model = _model()
        resp = {"object": "chat.completion.chunk"}
        assert model._get_thinking_state(resp) == -1


# ---------------------------------------------------------------------------
# _process_usage
# ---------------------------------------------------------------------------


class TestProcessUsage:
    """Tests for _process_usage."""

    def test_with_usage_data(self):
        """Parses token counts from usage dict."""
        model = _model()
        chunk = {"usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}}
        usage = model._process_usage(chunk)
        assert usage is not None
        assert usage.prompt_token_count == 10
        assert usage.candidates_token_count == 20
        assert usage.total_token_count == 30

    def test_without_usage_data(self):
        """Returns None when usage key is absent."""
        model = _model()
        assert model._process_usage({}) is None

    def test_usage_none(self):
        """Returns None when usage value is None."""
        model = _model()
        assert model._process_usage({"usage": None}) is None


# ---------------------------------------------------------------------------
# _process_tool_call_delta
# ---------------------------------------------------------------------------


class TestProcessToolCallDelta:
    """Tests for _process_tool_call_delta."""

    def test_first_delta_creates_slot(self):
        """A delta at index 0 creates the first slot."""
        model = _model()
        acc: list[dict] = []
        delta = {
            ToolKey.ID: "call_abc",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "get_weather",
                ToolKey.ARGUMENTS: '{"city":'
            },
        }
        model._process_tool_call_delta(delta, acc)
        assert len(acc) == 1
        assert acc[0][ToolKey.ID] == "call_abc"
        assert acc[0][ToolKey.FUNCTION][ToolKey.NAME] == "get_weather"
        assert acc[0][ToolKey.FUNCTION][ToolKey.ARGUMENTS] == '{"city":'

    def test_subsequent_delta_appends_arguments(self):
        """Subsequent deltas append to the argument string."""
        model = _model()
        acc: list[dict] = [{
            ToolKey.ID: "call_abc",
            ToolKey.TYPE: ToolKey.FUNCTION,
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: '{"a":'
            },
            ToolKey.THOUGHT_SIGNATURE: "",
        }]
        delta = {
            "index": 0,
            ToolKey.FUNCTION: {
                ToolKey.ARGUMENTS: '"b"}'
            },
        }
        model._process_tool_call_delta(delta, acc)
        assert acc[0][ToolKey.FUNCTION][ToolKey.ARGUMENTS] == '{"a":"b"}'

    def test_none_id_preserves_existing(self):
        """A delta with None ID keeps the existing ID."""
        model = _model()
        acc: list[dict] = [{
            ToolKey.ID: "call_orig",
            ToolKey.TYPE: ToolKey.FUNCTION,
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: ""
            },
            ToolKey.THOUGHT_SIGNATURE: "",
        }]
        delta = {"index": 0, ToolKey.ID: None, ToolKey.FUNCTION: {ToolKey.ARGUMENTS: "x"}}
        model._process_tool_call_delta(delta, acc)
        assert acc[0][ToolKey.ID] == "call_orig"

    def test_thought_signature_from_provider_specific_fields(self):
        """Extracts thought_signature from provider_specific_fields."""
        model = _model()
        acc: list[dict] = []
        delta = {
            "index": 0,
            ToolKey.PROVIDER_SPECIFIC_FIELDS: {
                ToolKey.THOUGHT_SIGNATURE: "sig123"
            },
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: "{}"
            },
        }
        model._process_tool_call_delta(delta, acc)
        assert acc[0][ToolKey.THOUGHT_SIGNATURE] == "sig123"


# ---------------------------------------------------------------------------
# _create_complete_tool_calls
# ---------------------------------------------------------------------------


class TestCreateCompleteToolCalls:
    """Tests for _create_complete_tool_calls."""

    def test_empty_list_returns_none(self):
        """Returns None for empty accumulated list."""
        model = _model()
        assert model._create_complete_tool_calls([]) is None

    def test_valid_tool_call(self):
        """Valid accumulated data produces ToolCall objects."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "search",
                ToolKey.ARGUMENTS: '{"q":"test"}'
            },
            ToolKey.THOUGHT_SIGNATURE: None,
        }]
        result = model._create_complete_tool_calls(acc)
        assert result is not None
        assert len(result) == 1
        assert result[0].name == "search"
        assert result[0].arguments == {"q": "test"}

    def test_malformed_json_repaired(self):
        """Malformed JSON arguments are repaired after stream completion."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: '{"queries": [{"sql": "xxx", "csv_filename": "xxx"]}}',
            },
        }]
        result = model._create_complete_tool_calls(acc)
        assert result is not None
        assert result[0].arguments == {
            "queries": [{
                "sql": "xxx",
                "csv_filename": "xxx",
            }],
        }

    def test_empty_arguments_yields_empty_dict(self):
        """Empty argument string produces empty dict."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: ""
            },
        }]
        result = model._create_complete_tool_calls(acc)
        assert result is not None
        assert result[0].arguments == {}

    def test_missing_id_generates_fallback(self):
        """Missing ID gets a generated fallback."""
        model = _model()
        acc = [{
            ToolKey.ID: "",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: "{}"
            },
        }]
        result = model._create_complete_tool_calls(acc)
        assert result is not None
        assert result[0].id.startswith("call_")

    def test_missing_name_skipped(self):
        """Entry without a function name is skipped."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "",
                ToolKey.ARGUMENTS: "{}"
            },
        }]
        assert model._create_complete_tool_calls(acc) is None


# ---------------------------------------------------------------------------
# _verify_text_content_in_openai_message_response
# ---------------------------------------------------------------------------


class TestVerifyTextContentInMessageResponse:
    """Tests for _verify_text_content_in_openai_message_response."""

    def test_has_content(self):
        """Returns True when message has content key."""
        model = _model()
        resp = {"choices": [{"message": {"content": "hi"}}]}
        assert model._verify_text_content_in_openai_message_response(resp) is True

    def test_no_message_key(self):
        """Returns False when message key is missing."""
        model = _model()
        resp = {"choices": [{"delta": {"content": "hi"}}]}
        assert model._verify_text_content_in_openai_message_response(resp) is False

    def test_choices_none(self):
        """Returns False when choices is None."""
        model = _model()
        resp = {"choices": None}
        assert model._verify_text_content_in_openai_message_response(resp) is False

    def test_allow_content_none_true(self):
        """With allow_content_none=True, returns True if message exists."""
        model = _model()
        resp = {"choices": [{"message": {}}]}
        assert model._verify_text_content_in_openai_message_response(resp, allow_content_none=True) is True


# ---------------------------------------------------------------------------
# _process_tool_calls_from_message
# ---------------------------------------------------------------------------


class TestProcessToolCallsFromMessage:
    """Tests for _process_tool_calls_from_message."""

    def test_no_tool_calls(self):
        """Returns None when no tool_calls present."""
        model = _model()
        assert model._process_tool_calls_from_message({}) is None

    def test_valid_tool_calls(self):
        """Parses well-formed tool calls from message."""
        model = _model()
        message = {
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "search",
                    "arguments": '{"q":"hello"}'
                },
            }]
        }
        result = model._process_tool_calls_from_message(message)
        assert result is not None
        assert len(result) == 1
        assert result[0].name == "search"
        assert result[0].arguments == {"q": "hello"}

    def test_unrecoverable_json_preserved(self):
        """Unrecoverable arguments retain their raw value and JSON error."""
        model = _model()
        message = {
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "f",
                    "arguments": "NOT_JSON"
                },
            }]
        }
        result = model._process_tool_calls_from_message(message)
        assert result is not None
        argument_errors = result[0].arguments[TOOL_CALL_ARGUMENT_ERRORS]
        assert argument_errors["raw_arguments"] == "NOT_JSON"
        assert "Expecting value" in argument_errors["json_error"]

    def test_none_entry_skipped(self):
        """None entries in tool_calls list are skipped."""
        model = _model()
        message = {"tool_calls": [None]}
        assert model._process_tool_calls_from_message(message) is None

    def test_thought_signature_from_provider_specific(self):
        """Extracts thought_signature from provider_specific_fields."""
        model = _model()
        message = {
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "f",
                    "arguments": "{}"
                },
                "provider_specific_fields": {
                    "thought_signature": "sig_abc"
                },
            }]
        }
        result = model._process_tool_calls_from_message(message)
        assert result is not None
        assert result[0].thought_signature == "sig_abc"


# ---------------------------------------------------------------------------
# _process_usage_from_response
# ---------------------------------------------------------------------------


class TestProcessUsageFromResponse:
    """Tests for _process_usage_from_response."""

    def test_with_usage(self):
        """Correctly maps usage fields."""
        model = _model()
        resp = {"usage": {"prompt_tokens": 5, "completion_tokens": 15, "total_tokens": 20}}
        usage = model._process_usage_from_response(resp)
        assert usage is not None
        assert usage.prompt_token_count == 5

    def test_without_usage(self):
        """Returns None when usage key is absent."""
        model = _model()
        assert model._process_usage_from_response({}) is None


# ---------------------------------------------------------------------------
# _create_response_without_content / _create_response_with_content
# ---------------------------------------------------------------------------


class TestCreateResponseHelpers:
    """Tests for _create_response_without_content and _create_response_with_content."""

    def test_without_content_stop(self):
        """No error_code when finish_reason is stop."""
        model = _model()
        resp = {
            "id": "resp_1",
            "choices": [{
                "finish_reason": "stop"
            }],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "total_tokens": 3
            },
        }
        result = model._create_response_without_content(resp)
        assert result.content is None
        assert result.error_code is None
        assert result.finish_reason == GenaiFinishReason.STOP
        assert result.finish_reason_raw == "stop"
        assert result.response_id == "resp_1"

    def test_without_content_length(self):
        """Error_code set when finish_reason is length."""
        model = _model()
        resp = {"id": "r2", "choices": [{"finish_reason": "length"}]}
        result = model._create_response_without_content(resp)
        assert result.error_code == "length"
        assert result.finish_reason == GenaiFinishReason.MAX_TOKENS
        assert result.finish_reason_raw == "length"

    def test_with_content_text_only(self):
        """Text content response has text part."""
        model = _model()
        resp = {
            "id": "r3",
            "choices": [{
                "message": {
                    "content": "hello",
                    "role": "assistant"
                },
                "finish_reason": "stop"
            }],
        }
        result = model._create_response_with_content(resp)
        assert result.content is not None
        assert result.content.parts[0].text == "hello"

    def test_with_content_tool_calls(self):
        """Response with tool calls creates function_call parts."""
        model = _model()
        resp = {
            "choices": [{
                "message": {
                    "content":
                    None,
                    "role":
                    "assistant",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "search",
                            "arguments": '{"q":"hi"}'
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }
        result = model._create_response_with_content(resp)
        fc_parts = [p for p in result.content.parts if p.function_call]
        assert len(fc_parts) == 1
        assert fc_parts[0].function_call.name == "search"
        assert result.finish_reason == GenaiFinishReason.STOP
        assert result.finish_reason_raw == "tool_calls"

    def test_with_content_content_filter(self):
        """content_filter maps to SAFETY while the raw value is preserved."""
        model = _model()
        resp = {
            "choices": [{
                "message": {
                    "content": "partial",
                    "role": "assistant"
                },
                "finish_reason": "content_filter"
            }],
        }
        result = model._create_response_with_content(resp)
        assert result.error_code == "content_filter"
        assert result.finish_reason == GenaiFinishReason.SAFETY
        assert result.finish_reason_raw == "content_filter"

    def test_responses_finish_reason_completed(self):
        """Responses API 'completed' maps to STOP."""
        raw, normalized = OpenAIModel._responses_finish_reason({"status": "completed"})
        assert raw == "completed"
        assert normalized == GenaiFinishReason.STOP

    def test_responses_finish_reason_incomplete_max_tokens(self):
        """Responses API 'incomplete' + max_output_tokens maps to MAX_TOKENS."""
        raw, normalized = OpenAIModel._responses_finish_reason({
            "status": "incomplete",
            "incomplete_details": {
                "reason": "max_output_tokens"
            },
        })
        assert raw == "max_output_tokens"
        assert normalized == GenaiFinishReason.MAX_TOKENS

    def test_responses_response_carries_finish_reason(self):
        """_create_responses_response writes both fields."""
        model = _model()
        result = model._create_responses_response({
            "id": "r1",
            "status": "completed",
            "output": [],
        })
        assert result.finish_reason == GenaiFinishReason.STOP
        assert result.finish_reason_raw == "completed"

    def test_with_content_empty_fallback(self):
        """Response with no text and no tool calls produces empty text part."""
        model = _model()
        resp = {
            "choices": [{
                "message": {
                    "content": None,
                    "role": "assistant"
                },
                "finish_reason": "stop"
            }],
        }
        result = model._create_response_with_content(resp)
        assert result.content is not None
        assert result.content.parts[0].text == ""


# ---------------------------------------------------------------------------
# _convert_tools_to_openai_format
# ---------------------------------------------------------------------------


class TestConvertToolsToOpenAIFormat:
    """Tests for _convert_tools_to_openai_format."""

    def test_basic_function_declaration(self):
        """Converts a FunctionDeclaration to OpenAI tool dict."""
        model = _model()
        fd = FunctionDeclaration(name="greet", description="Say hello")
        tool = Tool(function_declarations=[fd])
        result = model._convert_tools_to_openai_format([tool])
        assert len(result) == 1
        assert result[0]["function"]["name"] == "greet"
        assert result[0]["function"]["parameters"] == {"type": "object", "properties": {}}

    def test_with_parameters_schema(self):
        """Converts parameters schema correctly."""
        model = _model()
        schema = Schema(
            type=Type.OBJECT,
            properties={"city": Schema(type=Type.STRING, description="City name")},
            required=["city"],
        )
        fd = FunctionDeclaration(name="weather", description="Get weather", parameters=schema)
        tool = Tool(function_declarations=[fd])
        result = model._convert_tools_to_openai_format([tool])
        params = result[0]["function"]["parameters"]
        assert params["type"] == "object"
        assert "city" in params["properties"]
        assert params["required"] == ["city"]

    def test_with_parameters_json_schema(self):
        """Preserves nested raw JSON Schema used by OpenAPI tools."""
        model = _model()
        json_schema = {
            "type": "object",
            "properties": {
                "request_body": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                        },
                        "species": {
                            "type": "string",
                        },
                    },
                    "required": ["name", "species"],
                },
            },
            "required": ["request_body"],
        }
        fd = FunctionDeclaration(
            name="create_pet",
            parameters_json_schema=json_schema,
        )
        tool = Tool(function_declarations=[fd])

        result = model._convert_tools_to_openai_format([tool])
        params = result[0]["function"]["parameters"]

        assert params == json_schema
        params["properties"]["request_body"]["required"].append("age")
        assert fd.parameters_json_schema == json_schema

    def test_parameters_json_schema_takes_precedence(self):
        """Prefers raw JSON Schema when both schema forms are populated."""
        model = _model()
        fd = FunctionDeclaration(
            name="lookup",
            parameters=Schema(
                type=Type.OBJECT,
                properties={
                    "legacy": Schema(type=Type.STRING),
                },
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "string",
                    },
                },
                "required": ["item_id"],
            },
        )
        tool = Tool(function_declarations=[fd])

        result = model._convert_tools_to_openai_format([tool])

        assert result[0]["function"]["parameters"] == fd.parameters_json_schema


# ---------------------------------------------------------------------------
# _convert_schema_to_openai_format
# ---------------------------------------------------------------------------


class TestConvertSchemaToOpenAIFormat:
    """Tests for _convert_schema_to_openai_format."""

    def test_empty_schema(self):
        """None schema returns default object structure."""
        model = _model()
        assert model._convert_schema_to_openai_format(None) == {"type": "object", "properties": {}}

    def test_string_type(self):
        """String type schema converts correctly."""
        model = _model()
        schema = Schema(type=Type.STRING, description="A name")
        result = model._convert_schema_to_openai_format(schema)
        assert result["type"] == "string"
        assert result["description"] == "A name"

    def test_array_type_with_items(self):
        """Array schema includes items sub-schema."""
        model = _model()
        schema = Schema(type=Type.ARRAY, items=Schema(type=Type.STRING))
        result = model._convert_schema_to_openai_format(schema)
        assert result["type"] == "array"
        assert result["items"]["type"] == "string"

    def test_object_type_without_explicit_type(self):
        """Schema without explicit type defaults to object."""
        model = _model()
        schema = Schema(properties={"x": Schema(type=Type.INTEGER)})
        result = model._convert_schema_to_openai_format(schema)
        assert result["type"] == "object"
        assert "x" in result["properties"]

    def test_numeric_enum_decoded(self):
        """String-encoded numeric enum is restored to typed values."""
        model = _model()
        schema = Schema(type=Type.NUMBER, enum=["0", "1"], format="enum")
        result = model._convert_schema_to_openai_format(schema)
        assert result == {"type": "number", "enum": [0, 1]}

    def test_string_enum_preserved(self):
        """String enum values are forwarded unchanged."""
        model = _model()
        schema = Schema(type=Type.STRING, enum=["a", "b"])
        result = model._convert_schema_to_openai_format(schema)
        assert result["enum"] == ["a", "b"]

    def test_boolean_enum_decoded(self):
        """String-encoded boolean enum is restored to booleans."""
        model = _model()
        schema = Schema(type=Type.BOOLEAN, enum=["true", "false"], format="enum")
        result = model._convert_schema_to_openai_format(schema)
        assert result["enum"] == [True, False]

    def test_invalid_enum_dropped(self):
        """Enum values that do not match the type are dropped."""
        model = _model()
        schema = Schema(type=Type.INTEGER, enum=["a"], format="enum")
        result = model._convert_schema_to_openai_format(schema)
        assert "enum" not in result

    def test_enum_format_marker_not_emitted(self):
        """The GenAI-internal format marker is not sent to OpenAI."""
        model = _model()
        schema = Schema(type=Type.INTEGER, enum=["1", "2"], format="enum")
        result = model._convert_schema_to_openai_format(schema)
        assert "format" not in result

    def test_optional_parameter_uses_any_of(self):
        """Nullable scalar schemas use anyOf with null."""
        model = _model()
        schema = Schema(type=Type.STRING, nullable=True)
        result = model._convert_schema_to_openai_format(schema)
        assert result == {"anyOf": [{"type": "string"}, {"type": "null"}]}


# ---------------------------------------------------------------------------
# _ensure_additional_properties_false
# ---------------------------------------------------------------------------


class TestEnsureAdditionalPropertiesFalse:
    """Tests for _ensure_additional_properties_false."""

    def test_gpt_model_adds_field(self):
        """GPT model adds additionalProperties: false to object schemas."""
        model = _model(model_name="gpt-4")
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        result = model._ensure_additional_properties_false(schema)
        assert result["additionalProperties"] is False

    def test_non_gpt_model_returns_unchanged(self):
        """Non-GPT model returns schema unchanged."""
        model = _model(model_name="deepseek-chat")
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        result = model._ensure_additional_properties_false(schema)
        assert "additionalProperties" not in result

    def test_nested_objects(self):
        """Recursively processes nested object schemas for GPT models."""
        model = _model(model_name="gpt-4")
        schema = {
            "type": "object",
            "properties": {
                "inner": {
                    "type": "object",
                    "properties": {
                        "b": {
                            "type": "number"
                        }
                    }
                },
            },
        }
        result = model._ensure_additional_properties_false(schema)
        assert result["properties"]["inner"]["additionalProperties"] is False

    def test_non_dict_passthrough(self):
        """Non-dict values are passed through unchanged."""
        model = _model(model_name="gpt-4")
        assert model._ensure_additional_properties_false("not_a_dict") == "not_a_dict"


# ---------------------------------------------------------------------------
# _build_response_format
# ---------------------------------------------------------------------------


class TestBuildResponseFormat:
    """Tests for _build_response_format."""

    def test_json_mode_no_schema(self):
        """JSON mime type without schema returns json_object format."""
        model = _model()
        config = GenerateContentConfig(response_mime_type="application/json")
        result = model._build_response_format(config)
        assert result == {"type": "json_object"}

    def test_json_mode_with_json_schema(self):
        """JSON mime type with response_json_schema returns json_schema format."""
        model = _model()
        raw_schema = {"type": "object", "properties": {"name": {"type": "string"}}}
        config = GenerateContentConfig(response_mime_type="application/json", response_json_schema=raw_schema)
        result = model._build_response_format(config)
        assert result is not None
        assert result["type"] == "json_schema"

    def test_no_json_mime_type(self):
        """Non-JSON mime type returns None."""
        model = _model()
        config = GenerateContentConfig(response_mime_type="text/plain")
        assert model._build_response_format(config) is None


# ---------------------------------------------------------------------------
# _extract_http_options
# ---------------------------------------------------------------------------


class TestExtractHttpOptions:
    """Tests for _extract_http_options."""

    def test_no_http_options(self):
        """Returns empty dict when no http_options set."""
        model = _model()
        config = GenerateContentConfig()
        assert model._extract_http_options(config) == {}

    def test_with_timeout(self):
        """Converts millisecond timeout to seconds."""
        model = _model()
        config = MagicMock()
        config.http_options.headers = None
        config.http_options.timeout = 5000
        config.http_options.extra_body = None
        result = model._extract_http_options(config)
        assert result["timeout"] == 5.0

    def test_with_callable_headers(self):
        """Callable header values are invoked."""
        model = _model()
        config = MagicMock()
        config.http_options.headers = {"X-Token": lambda: "dynamic_token"}
        config.http_options.timeout = None
        config.http_options.extra_body = None
        result = model._extract_http_options(config)
        assert result["extra_headers"]["X-Token"] == "dynamic_token"

    def test_with_extra_body(self):
        """Extra body is passed through."""
        model = _model()
        config = MagicMock()
        config.http_options.headers = None
        config.http_options.timeout = None
        config.http_options.extra_body = {"custom_key": "custom_val"}
        result = model._extract_http_options(config)
        assert result["extra_body"]["custom_key"] == "custom_val"


# ---------------------------------------------------------------------------
# _merge_configs
# ---------------------------------------------------------------------------


class TestMergeConfigs:
    """Tests for _merge_configs."""

    def test_no_request_config_no_default(self):
        """Returns empty config when both are None."""
        model = _model()
        result = model._merge_configs(None)
        assert isinstance(result, GenerateContentConfig)

    def test_no_request_config_uses_default(self):
        """Uses default config when request config is None."""
        default = GenerateContentConfig(temperature=0.5)
        model = _model(generate_content_config=default)
        result = model._merge_configs(None)
        assert result.temperature == 0.5

    def test_request_config_overrides_default(self):
        """Request config values override default config."""
        default = GenerateContentConfig(temperature=0.5, top_p=0.9)
        model = _model(generate_content_config=default)
        req_cfg = GenerateContentConfig(temperature=0.2)
        result = model._merge_configs(req_cfg)
        assert result.temperature == 0.2
        assert result.top_p == 0.9

    def test_no_default_returns_request_config(self):
        """Without default, returns request config as-is."""
        model = _model()
        req_cfg = GenerateContentConfig(temperature=0.3)
        result = model._merge_configs(req_cfg)
        assert result.temperature == 0.3


# ---------------------------------------------------------------------------
# _set_thinking
# ---------------------------------------------------------------------------


class TestSetThinking:
    """Tests for _set_thinking."""

    def test_no_thinking_config(self):
        """Noop when thinking_config is absent."""
        model = _model()
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])
        http_options: dict = {}
        model._set_thinking(request, http_options)
        assert "extra_body" not in http_options

    def test_thinking_disabled(self):
        """Noop when include_thoughts is False."""
        model = _model()
        config = GenerateContentConfig(thinking_config=ThinkingConfig(include_thoughts=False))
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        http_options: dict = {}
        model._set_thinking(request, http_options)
        assert "extra_body" not in http_options

    def test_thinking_budget_zero_disables(self):
        """Budget 0 sets thinking_enabled to False."""
        model = _model()
        config = GenerateContentConfig(
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=0),
            max_output_tokens=1000,
        )
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        http_options: dict = {}
        model._set_thinking(request, http_options)
        assert http_options["extra_body"]["thinking_enabled"] is False

    def test_thinking_budget_auto(self):
        """Budget -1 enables thinking without setting tokens."""
        model = _model()
        config = GenerateContentConfig(
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=-1),
            max_output_tokens=2000,
        )
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        http_options: dict = {}
        model._set_thinking(request, http_options)
        assert http_options["extra_body"]["thinking_enabled"] is True
        assert "thinking_tokens" not in http_options["extra_body"]

    def test_thinking_budget_positive(self):
        """Positive budget sets thinking_tokens."""
        model = _model()
        config = GenerateContentConfig(
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=500),
            max_output_tokens=2000,
        )
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        http_options: dict = {}
        model._set_thinking(request, http_options)
        assert http_options["extra_body"]["thinking_tokens"] == 500

    def test_thinking_budget_exceeds_max_tokens_raises(self):
        """Budget exceeding max_output_tokens raises ValueError."""
        model = _model()
        config = GenerateContentConfig(
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=5000),
            max_output_tokens=2000,
        )
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        with pytest.raises(ValueError, match="must be between"):
            model._set_thinking(request, {})

    def test_thinking_no_max_output_tokens_raises(self):
        """Missing max_output_tokens with budget raises ValueError."""
        model = _model()
        config = GenerateContentConfig(thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=500), )
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        with pytest.raises(ValueError, match="max_output_tokens must be set"):
            model._set_thinking(request, {})

    def test_thinking_budget_negative_invalid(self):
        """Negative budget other than -1 raises ValueError."""
        model = _model()
        config = GenerateContentConfig(
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=-5),
            max_output_tokens=2000,
        )
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")], config=config)
        with pytest.raises(ValueError, match="Invalid thinking_budget value"):
            model._set_thinking(request, {})


# ---------------------------------------------------------------------------
# _format_messages
# ---------------------------------------------------------------------------


class TestFormatMessages:
    """Tests for _format_messages."""

    def test_simple_user_message(self):
        """Single user text produces one user message."""
        model = _model()
        content = Content(parts=[Part.from_text(text="hi")], role="user")
        config = GenerateContentConfig()
        request = _request([content], config=config)
        msgs = model._format_messages(request)
        assert any(m["role"] == "user" and m["content"] == "hi" for m in msgs)

    def test_model_role_mapped_to_assistant(self):
        """Content with role='model' becomes 'assistant' in output."""
        model = _model()
        content = Content(parts=[Part.from_text(text="reply")], role="model")
        config = GenerateContentConfig()
        request = _request([content], config=config)
        msgs = model._format_messages(request)
        assert msgs[-1]["role"] == "assistant"

    def test_system_instruction_prepended(self):
        """System instruction appears as the first message."""
        model = _model()
        content = Content(parts=[Part.from_text(text="q")], role="user")
        config = GenerateContentConfig(system_instruction="Be concise.")
        request = _request([content], config=config)
        msgs = model._format_messages(request)
        assert msgs[0]["role"] == "system"
        assert "Be concise" in msgs[0]["content"]

    def test_function_response_as_tool_message(self):
        """Function responses become tool role messages."""
        model = _model()
        fr = FunctionResponse(name="search", response={"result": "ok"})
        fr.id = "call_123"
        part = Part(function_response=fr)
        # Need an assistant message with tool call first, then tool response
        fc_part = Part.from_function_call(name="search", args={"q": "test"})
        fc_part.function_call.id = "call_123"
        assistant_content = Content(parts=[fc_part], role="model")
        tool_content = Content(parts=[part], role="user")
        config = GenerateContentConfig()
        request = _request([assistant_content, tool_content], config=config)
        msgs = model._format_messages(request)
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        assert len(tool_msgs) >= 1

    def test_multiple_text_parts_joined(self):
        """Multiple text parts in one content are joined with space."""
        model = _model()
        parts = [Part.from_text(text="hello"), Part.from_text(text="world")]
        content = Content(parts=parts, role="user")
        config = GenerateContentConfig()
        request = _request([content], config=config)
        msgs = model._format_messages(request)
        user_msgs = [m for m in msgs if m.get("role") == "user"]
        assert any("hello world" in str(m.get("content", "")) for m in user_msgs)

    def test_default_adapter_replays_reasoning_content(self):
        """Thought parts are carried back on assistant history by default."""
        model = _model()
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(
            parts=[thought_part, Part.from_text(text="visible answer")],
            role="model",
        )

        msgs = model._format_messages(_request([content], config=GenerateContentConfig()))

        assert msgs == [{
            "role": "assistant",
            "content": "visible answer",
            "reasoning_content": "internal reasoning",
        }]

    def test_default_adapter_replays_reasoning_content_with_tools(self):
        """Tool-calling requests carry the reasoning back on assistant history."""
        model = _model()
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(
            parts=[thought_part, Part.from_text(text="visible answer")],
            role="model",
        )

        msgs = model._format_messages(_request([content], config=GenerateContentConfig(tools=[_weather_tool()])))

        assert msgs == [{
            "role": "assistant",
            "content": "visible answer",
            "reasoning_content": "internal reasoning",
        }]

    def test_deepseek_replays_reasoning_content_with_tools(self):
        """DeepSeek thinking mode requires the reasoning back once tools are used."""
        model = _model(model_name="deepseek-v4-flash")
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        function_call_part = Part.from_function_call(name="get_weather", args={"city": "Beijing"})
        function_call_part.function_call.id = "call_weather"
        content = Content(parts=[thought_part, function_call_part], role="model")

        msgs = model._format_messages(_request([content], config=GenerateContentConfig(tools=[_weather_tool()])))

        assert msgs[0]["reasoning_content"] == "internal reasoning"
        assert msgs[0]["tool_calls"][0]["function"]["name"] == "get_weather"

    def test_assistant_without_thought_parts_gets_empty_reasoning_content(self):
        """Explicitly enabled thinking pads the turns that answered without reasoning."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(
            tools=[_weather_tool()],
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=-1),
        )

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer",
                "reasoning_content": "internal reasoning"
            },
            {
                "role": "assistant",
                "content": "plain answer",
                "reasoning_content": ""
            },
        ]

    def test_unconfigured_request_does_not_backfill_reasoning_content(self):
        """Nothing configured leaves the provider default alone, so no empty field."""
        model = _model(model_name="deepseek-v4-flash")

        msgs = model._format_messages(
            _request(_reasoning_history(), config=GenerateContentConfig(tools=[_weather_tool()])))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer",
                "reasoning_content": "internal reasoning"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_disabled_thinking_config_drops_reasoning_content(self):
        """include_thoughts=False strips the real reasoning as well."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(thinking_config=ThinkingConfig(include_thoughts=False))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_zero_thinking_budget_drops_reasoning_content(self):
        """thinking_budget=0 is the other way to turn thinking off."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=0))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_extra_body_enabled_thinking_backfills_reasoning_content(self):
        """A caller-supplied thinking.type=enabled is enough to backfill."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(extra_body={"thinking": {"type": "enabled"}}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs[0]["reasoning_content"] == "internal reasoning"
        assert msgs[1] == {"role": "assistant", "content": "plain answer", "reasoning_content": ""}

    def test_extra_body_disabled_thinking_drops_reasoning_content(self):
        """A caller-supplied thinking.type=disabled strips the real reasoning too."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(extra_body={"thinking": {"type": "disabled"}}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_chat_template_kwargs_thinking_backfills_reasoning_content(self):
        """The gateway spelling chat_template_kwargs.thinking=true is explicit too."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(extra_body={"chat_template_kwargs": {
            "thinking": True
        }}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs[0]["reasoning_content"] == "internal reasoning"
        assert msgs[1] == {"role": "assistant", "content": "plain answer", "reasoning_content": ""}

    def test_chat_template_kwargs_disabled_thinking_drops_reasoning_content(self):
        """The gateway spelling chat_template_kwargs.thinking=false strips everything."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(
            extra_body={"chat_template_kwargs": {
                "thinking": False
            }}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_chat_template_kwargs_enable_thinking_backfills_reasoning_content(self):
        """The vLLM/SGLang spelling chat_template_kwargs.enable_thinking=true."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(
            extra_body={"chat_template_kwargs": {
                "enable_thinking": True
            }}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs[0]["reasoning_content"] == "internal reasoning"
        assert msgs[1] == {"role": "assistant", "content": "plain answer", "reasoning_content": ""}

    def test_chat_template_kwargs_enable_thinking_false_drops_reasoning_content(self):
        """The vLLM/SGLang spelling chat_template_kwargs.enable_thinking=false."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(
            extra_body={"chat_template_kwargs": {
                "enable_thinking": False
            }}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_top_level_enable_thinking_backfills_reasoning_content(self):
        """The DashScope spelling puts enable_thinking at the top of extra_body."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(extra_body={"enable_thinking": True}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs[0]["reasoning_content"] == "internal reasoning"
        assert msgs[1] == {"role": "assistant", "content": "plain answer", "reasoning_content": ""}

    def test_top_level_enable_thinking_false_drops_reasoning_content(self):
        """The DashScope spelling with enable_thinking=false strips everything."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(extra_body={"enable_thinking": False}))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_conflicting_thinking_spellings_resolve_to_off(self):
        """One spelling saying off wins over another saying on."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(http_options=HttpOptions(
            extra_body={
                "thinking": {
                    "type": "enabled"
                },
                "chat_template_kwargs": {
                    "enable_thinking": False
                },
            }))

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_thinking_config_wins_over_extra_body(self):
        """The adapter derives extra_body.thinking from thinking_config, so it decides."""
        model = _model(model_name="deepseek-v4-flash")
        config = GenerateContentConfig(
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=-1),
            http_options=HttpOptions(extra_body={"thinking": {
                "type": "disabled"
            }}),
        )

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs[0]["reasoning_content"] == "internal reasoning"
        assert msgs[1] == {"role": "assistant", "content": "plain answer", "reasoning_content": ""}

    def test_pure_reasoning_turn_is_emitted(self):
        """A turn with only thought parts still produces a message to replay."""
        model = _model()
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(parts=[thought_part], role="model")

        msgs = model._format_messages(_request([content], config=GenerateContentConfig()))

        assert msgs == [{"role": "assistant", "content": "", "reasoning_content": "internal reasoning"}]

    def test_pure_reasoning_turn_is_dropped_when_thinking_is_off(self):
        """With thinking off the reasoning is gone, so nothing is left to emit."""
        model = _model(model_name="deepseek-v4-flash")
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(parts=[thought_part], role="model")
        config = GenerateContentConfig(thinking_config=ThinkingConfig(include_thoughts=False))

        msgs = model._format_messages(_request([content], config=config))

        assert msgs == []

    def test_user_role_thought_part_is_not_replayed(self):
        """Thought parts never come from the caller, so user turns carry no reasoning."""
        model = _model(model_name="deepseek-v4-flash")
        thought_part = Part.from_text(text="user side reasoning")
        thought_part.thought = True
        content = Content(parts=[thought_part, Part.from_text(text="hi")], role="user")

        msgs = model._format_messages(_request([content], config=GenerateContentConfig()))

        assert msgs == [{"role": "user", "content": "hi"}]

    def test_user_role_thought_part_is_not_backfilled_when_thinking_is_on(self):
        """An explicitly enabled request still leaves user turns without reasoning."""
        model = _model(model_name="deepseek-v4-flash")
        thought_part = Part.from_text(text="user side reasoning")
        thought_part.thought = True
        content = Content(parts=[thought_part, Part.from_text(text="hi")], role="user")
        config = GenerateContentConfig(thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=-1))

        msgs = model._format_messages(_request([content], config=config))

        assert msgs == [{"role": "user", "content": "hi"}]

    def test_tool_prompt_mode_replays_reasoning_content(self):
        """ToolPrompt mode replays reasoning through the adapter default as well."""
        model = _model(add_tools_to_prompt=True)
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(
            parts=[thought_part, Part.from_text(text="visible answer")],
            role="model",
        )

        msgs = model._format_messages(_request([content], config=GenerateContentConfig(tools=[_weather_tool()])))

        assistant_message = next(message for message in msgs if message["role"] == "assistant")
        assert assistant_message == {
            "role": "assistant",
            "content": "visible answer",
            "reasoning_content": "internal reasoning",
        }

    def test_responses_api_does_not_replay_reasoning_content(self):
        """The Responses API replays reasoning items, not reasoning_content."""
        model = _model(use_responses_api=True)
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(
            parts=[thought_part, Part.from_text(text="visible answer")],
            role="model",
        )

        msgs = model._format_messages(_request([content], config=GenerateContentConfig(tools=[_weather_tool()])))

        assert msgs == [{"role": "assistant", "content": "visible answer"}]

    def test_responses_api_does_not_backfill_when_thinking_is_on(self):
        """Explicitly enabled thinking does not add reasoning_content to Responses requests."""
        model = _model(use_responses_api=True)
        config = GenerateContentConfig(
            tools=[_weather_tool()],
            thinking_config=ThinkingConfig(include_thoughts=True, thinking_budget=-1),
        )

        msgs = model._format_messages(_request(_reasoning_history(), config=config))

        assert msgs == [
            {
                "role": "assistant",
                "content": "visible answer"
            },
            {
                "role": "assistant",
                "content": "plain answer"
            },
        ]

    def test_hy3_preview_replays_reasoning_content_without_tools_array(self):
        """hy3-preview uses ToolPrompt and still replays within the user turn."""
        model = _model(model_name="hy3-preview", add_tools_to_prompt=True)
        thought_part = Part.from_text(text="internal reasoning")
        thought_part.thought = True
        content = Content(
            parts=[thought_part, Part.from_text(text="visible answer")],
            role="model",
        )

        msgs = model._format_messages(_request([content], config=GenerateContentConfig()))

        assert msgs == [{
            "role": "assistant",
            "content": "visible answer",
            "reasoning_content": "internal reasoning",
        }]

    def test_hy3_alias_does_not_use_hy3_adapter(self):
        """Only the exact hy3 model name disables thought_signature on tool calls."""
        function_call_part = Part.from_function_call(name="get_weather", args={"city": "Beijing"})
        function_call_part.function_call.id = "call_weather"
        content = Content(parts=[function_call_part], role="model")
        request = _request([content], config=GenerateContentConfig())

        hy3_message = _model(model_name="hy3")._format_messages(request)[0]
        alias_message = _model(model_name="hy3-external")._format_messages(request)[0]

        assert "thought_signature" not in hy3_message["tool_calls"][0]
        assert "thought_signature" in alias_message["tool_calls"][0]

    def test_hy3_preserves_reasoning_content_with_tool_call(self):
        """hy3 replays reasoning_content alongside its native tool call."""
        model = _model(model_name="hy3")
        thought_part = Part.from_text(text="I should call the weather tool.")
        thought_part.thought = True
        function_call_part = Part.from_function_call(name="get_weather", args={"city": "Beijing"})
        function_call_part.function_call.id = "call_weather"
        function_response_part = Part.from_function_response(
            name="get_weather",
            response={"temperature": "25°C"},
        )
        function_response_part.function_response.id = "call_weather"
        request = _request(
            [
                Content(parts=[thought_part, function_call_part], role="model"),
                Content(parts=[function_response_part], role="user"),
            ],
            config=GenerateContentConfig(),
        )

        msgs = model._format_messages(request)

        assistant_message = next(message for message in msgs if message["role"] == "assistant")
        assert assistant_message["content"] == ""
        assert assistant_message["reasoning_content"] == "I should call the weather tool."
        assert assistant_message["tool_calls"][0]["function"]["name"] == "get_weather"

    def test_hy3_preserves_reasoning_content_from_request_history(self):
        """Regression: history processing must not discard hy3 thought parts."""
        model = _model(model_name="hy3")
        processor = RequestProcessor()
        request = _request([], config=GenerateContentConfig())
        thought_part = Part.from_text(text="I should call the weather tool.")
        thought_part.thought = True
        function_call_part = Part.from_function_call(name="get_weather", args={"city": "Beijing"})
        function_call_part.function_call.id = "call_weather"
        function_response_part = Part.from_function_response(
            name="get_weather",
            response={"temperature": "25°C"},
        )
        function_response_part.function_response.id = "call_weather"
        processor._add_content_to_request(
            request,
            Event(
                invocation_id="invocation",
                author="assistant",
                content=Content(parts=[thought_part, function_call_part], role="model"),
            ),
        )
        processor._add_content_to_request(
            request,
            Event(
                invocation_id="invocation",
                author="assistant",
                content=Content(parts=[function_response_part], role="user"),
            ),
        )

        msgs = model._format_messages(request)

        assistant_message = next(message for message in msgs if message["role"] == "assistant")
        assert assistant_message["reasoning_content"] == "I should call the weather tool."


# ---------------------------------------------------------------------------
# _validate_and_fix_openai_messages
# ---------------------------------------------------------------------------


class TestValidateAndFixOpenAIMessages:
    """Tests for _validate_and_fix_openai_messages."""

    def test_empty_messages(self):
        """Empty list returned as-is."""
        model = _model()
        assert model._validate_and_fix_openai_messages([]) == []

    def test_adds_dummy_tool_responses_for_pending_calls(self):
        """Adds dummy tool responses when tool calls are pending before a user message."""
        model = _model()
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "f",
                        "arguments": "{}"
                    }
                }],
            },
            {
                "role": "user",
                "content": "next question"
            },
        ]
        fixed = model._validate_and_fix_openai_messages(messages)
        tool_msgs = [m for m in fixed if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["tool_call_id"] == "call_1"

    def test_matching_tool_response_clears_pending(self):
        """A matching tool response removes the pending call."""
        model = _model()
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "f",
                        "arguments": "{}"
                    }
                }],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": "result"
            },
            {
                "role": "user",
                "content": "thanks"
            },
        ]
        fixed = model._validate_and_fix_openai_messages(messages)
        dummy_msgs = [m for m in fixed if m.get("role") == "tool" and "completed by system" in m.get("content", "")]
        assert len(dummy_msgs) == 0

    def test_remaining_pending_calls_at_end(self):
        """Pending tool calls at the end of messages get dummy responses."""
        model = _model()
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_x",
                    "type": "function",
                    "function": {
                        "name": "f",
                        "arguments": "{}"
                    }
                }],
            },
        ]
        fixed = model._validate_and_fix_openai_messages(messages)
        assert any(m.get("tool_call_id") == "call_x" for m in fixed)


# ---------------------------------------------------------------------------
# _get_part_thought_signature / _set_part_thought_signature
# ---------------------------------------------------------------------------


class TestThoughtSignatureHelpers:
    """Tests for thought signature get/set helpers."""

    def test_get_missing_returns_dummy(self):
        """Missing thought_signature returns base64-encoded dummy."""
        model = _model()
        part = Part.from_text(text="hi")
        sig = model._get_part_thought_signature(part)
        assert sig == base64.b64encode(b"skip_thought_signature_validator").decode("utf-8")

    def test_get_bytes_encodes(self):
        """Bytes thought_signature is base64 encoded."""
        model = _model()
        part = Part.from_text(text="hi")
        part.thought_signature = b"raw_sig"
        sig = model._get_part_thought_signature(part)
        assert sig == base64.b64encode(b"raw_sig").decode("utf-8")

    def test_get_string_passthrough(self):
        """String thought_signature returned as-is."""
        model = _model()
        part = Part.from_text(text="hi")
        part.thought_signature = "already_encoded"
        sig = model._get_part_thought_signature(part)
        assert sig == "already_encoded"

    def test_set_none_noop(self):
        """Setting None thought_signature does nothing."""
        model = _model()
        part = Part.from_function_call(name="f", args={})
        model._set_part_thought_signature(part, None)
        assert not hasattr(part, "_thought_signature_set")

    def test_set_valid_base64(self):
        """Setting valid base64 string decodes to bytes on part."""
        model = _model()
        part = Part.from_function_call(name="f", args={})
        encoded = base64.b64encode(b"test_sig").decode("utf-8")
        model._set_part_thought_signature(part, encoded)
        assert getattr(part, "thought_signature") == b"test_sig"


# ---------------------------------------------------------------------------
# _process_chunk_without_content
# ---------------------------------------------------------------------------


class TestProcessChunkWithoutContent:
    """Tests for _process_chunk_without_content."""

    def test_finish_reason_extracted(self):
        """Finish reason is extracted from choice."""
        model = _model()
        chunk = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        acc: list[dict] = []
        reason, usage, delta_args = model._process_chunk_without_content(chunk, acc)
        assert reason == FinishReason.STOP
        assert usage is None

    def test_tool_call_deltas_processed(self):
        """Tool call deltas are accumulated and delta_arguments returned."""
        model = _model()
        chunk = {
            "choices": [{
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_1",
                        "function": {
                            "name": "f",
                            "arguments": '{"a":'
                        },
                    }]
                },
                "finish_reason": None,
            }]
        }
        acc: list[dict] = []
        reason, usage, delta_args = model._process_chunk_without_content(chunk, acc)
        assert 0 in delta_args
        assert delta_args[0] == '{"a":'
        assert len(acc) == 1

    def test_choices_none_returns_usage_only(self):
        """Choices=None returns only usage data."""
        model = _model()
        chunk = {"choices": None, "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}
        acc: list[dict] = []
        reason, usage, delta_args = model._process_chunk_without_content(chunk, acc)
        assert reason is None
        assert usage is not None
        assert usage.prompt_token_count == 1

    def test_delta_none(self):
        """Delta=None returns None for all."""
        model = _model()
        chunk = {"choices": [{"delta": None}]}
        acc: list[dict] = []
        reason, usage, delta_args = model._process_chunk_without_content(chunk, acc)
        assert reason is None
        assert usage is None


# ---------------------------------------------------------------------------
# _create_streaming_tool_call_response
# ---------------------------------------------------------------------------


class TestCreateStreamingToolCallResponse:
    """Tests for _create_streaming_tool_call_response."""

    def test_empty_accumulated_returns_none(self):
        """Returns None for empty accumulated tool calls."""
        model = _model()
        assert model._create_streaming_tool_call_response([]) is None

    def test_no_matching_delta_returns_none(self):
        """Returns None when no delta_arguments match."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "f",
                ToolKey.ARGUMENTS: "{}"
            },
        }]
        result = model._create_streaming_tool_call_response(acc, delta_arguments={1: "x"})
        assert result is None

    def test_matching_delta_creates_response(self):
        """Matching delta produces a partial LlmResponse."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "search",
                ToolKey.ARGUMENTS: '{"q":"hi"}'
            },
        }]
        result = model._create_streaming_tool_call_response(
            acc,
            delta_arguments={0: '"hi"}'},
            streaming_tool_names={"search"},
        )
        assert result is not None
        assert result.partial is True

    def test_filtered_by_streaming_tool_names(self):
        """Tools not in streaming_tool_names are excluded."""
        model = _model()
        acc = [{
            ToolKey.ID: "call_1",
            ToolKey.FUNCTION: {
                ToolKey.NAME: "other_tool",
                ToolKey.ARGUMENTS: "{}"
            },
        }]
        result = model._create_streaming_tool_call_response(
            acc,
            delta_arguments={0: "x"},
            streaming_tool_names={"search"},
        )
        assert result is None


# ---------------------------------------------------------------------------
# _log_unsupported_config_options
# ---------------------------------------------------------------------------


class TestLogUnsupportedConfigOptions:
    """Tests for _log_unsupported_config_options."""

    def test_logs_warning_for_unsupported(self):
        """Warning is logged when unsupported options are set."""
        model = _model()
        config = GenerateContentConfig(top_k=40)
        with patch("trpc_agent_sdk.models._openai_model.logger") as mock_logger:
            model._log_unsupported_config_options(config)
            mock_logger.warning.assert_called_once()
            assert "top_k" in mock_logger.warning.call_args[0][1]

    def test_no_warning_for_supported(self):
        """No warning when only supported options are used."""
        model = _model()
        config = GenerateContentConfig(temperature=0.5)
        with patch("trpc_agent_sdk.models._openai_model.logger") as mock_logger:
            model._log_unsupported_config_options(config)
            mock_logger.warning.assert_not_called()


# ---------------------------------------------------------------------------
# generate_async edge cases
# ---------------------------------------------------------------------------


class TestGenerateAsyncEdgeCases:
    """Edge case tests for _generate_async_impl via generate_async."""

    @pytest.mark.asyncio
    async def test_streaming_error_yields_error_response(self):
        """Streaming errors yield an error LlmResponse."""
        model = _model()
        content = Content(parts=[Part.from_text(text="hi")], role="user")
        request = _request([content])

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(side_effect=Exception("stream fail"))
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for r in model.generate_async(request, stream=True):
                responses.append(r)

            assert len(responses) == 1
            assert responses[0].error_code == "STREAMING_ERROR"

    @pytest.mark.asyncio
    async def test_non_streaming_with_additional_config_params(self):
        """Additional config params (frequency_penalty etc.) are passed through."""
        model = _model()
        content = Content(parts=[Part.from_text(text="hi")], role="user")
        config = GenerateContentConfig(
            max_output_tokens=100,
            frequency_penalty=0.5,
            presence_penalty=0.3,
            seed=42,
            candidate_count=2,
        )
        request = _request([content], config=config)

        mock_response = Mock()
        mock_response.model_dump.return_value = {
            "choices": [{
                "message": {
                    "content": "ok",
                    "role": "assistant"
                },
                "finish_reason": "stop"
            }],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2
            },
        }

        captured = {}

        async def capture_create(**kwargs):
            captured.update(kwargs)
            return mock_response

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = capture_create
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            async for _ in model.generate_async(request, stream=False):
                pass

        assert captured[ApiParamsKey.FREQUENCY_PENALTY] == 0.5
        assert captured[ApiParamsKey.PRESENCE_PENALTY] == 0.3
        assert captured[ApiParamsKey.SEED] == 42
        assert captured[ApiParamsKey.N] == 2

    @pytest.mark.asyncio
    async def test_non_streaming_extracts_provider_metadata(self):
        """Provider metadata is attached to a non-streaming response."""
        model = _model(response_metadata_extractor=lambda data: {"provider_request_id": data["providerRequestId"]}
                       if data.get("providerRequestId") else None)
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])
        mock_response = Mock()
        mock_response.model_dump.return_value = {
            "choices": [{
                "message": {
                    "content": "ok",
                    "role": "assistant"
                },
                "finish_reason": "stop",
            }],
            "usage": None,
            "providerRequestId": "request-123",
        }

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for response in model.generate_async(request, stream=False):
                responses.append(response)

        assert responses[0].custom_metadata == {"provider_response_metadata": {"provider_request_id": "request-123"}}

    @pytest.mark.asyncio
    async def test_non_streaming_extracts_nested_message_metadata(self):
        """Extractor can read vendor fields nested under choices[0].message."""

        def extract_metadata(response_data):
            choices = response_data.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            marker = message.get("venusMarker")
            if not isinstance(marker, dict):
                return None
            return {"venus_marker": {"span_id": marker["spanId"]}}

        model = _model(response_metadata_extractor=extract_metadata)
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])
        mock_response = Mock()
        mock_response.model_dump.return_value = {
            "choices": [{
                "message": {
                    "content": "ok",
                    "role": "assistant",
                    "venusMarker": {
                        "spanId": "nested-span"
                    },
                },
                "finish_reason": "stop",
            }],
            "usage":
            None,
        }

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for response in model.generate_async(request, stream=False):
                responses.append(response)

        assert responses[0].custom_metadata == {
            "provider_response_metadata": {
                "venus_marker": {
                    "span_id": "nested-span"
                }
            }
        }

    def test_extractor_exception_and_invalid_results_are_ignored(self):
        """Extractor failures must not break model calls."""

        def boom(_data):
            raise RuntimeError("bad extractor")

        model = _model(response_metadata_extractor=boom)
        assert model._extract_provider_response_metadata({"providerRequestId": "x"}) == {}

        model = _model(response_metadata_extractor=lambda _: "not-a-dict")
        assert model._extract_provider_response_metadata({"providerRequestId": "x"}) == {}

        model = _model(response_metadata_extractor=lambda _: None)
        assert model._extract_provider_response_metadata({"providerRequestId": "x"}) == {}

    @pytest.mark.asyncio
    async def test_streaming_with_thinking_content(self):
        """Streaming mode correctly tags reasoning_content as thought."""
        model = _model()
        content = Content(parts=[Part.from_text(text="think hard")], role="user")
        request = _request([content])

        chunk = Mock()
        chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "reasoning_content": "Let me think..."
                },
                "finish_reason": None
            }],
            "usage": None,
        }
        final_chunk = Mock()
        final_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "content": "The answer is 42"
                },
                "finish_reason": "stop"
            }],
            "usage": {
                "prompt_tokens": 5,
                "completion_tokens": 10,
                "total_tokens": 15
            },
        }

        async def mock_stream():
            yield chunk
            yield final_chunk

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_stream())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for r in model.generate_async(request, stream=True):
                responses.append(r)

        partial_responses = [r for r in responses if r.partial]
        thought_partials = [r for r in partial_responses if r.content and r.content.parts[0].thought]
        assert len(thought_partials) >= 1

    @pytest.mark.asyncio
    async def test_streamed_reasoning_and_tool_call_are_replayed_next_turn(self):
        """The streamed turn keeps its thought part and replays it on the next request."""
        model = _model(model_name="deepseek-v4-flash")
        request = _request([Content(parts=[Part.from_text(text="杭州天气?")], role="user")])

        reasoning_chunk = Mock()
        reasoning_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "reasoning_content": "I should call get_weather."
                },
                "finish_reason": None
            }],
            "usage": None,
        }
        tool_call_chunk = Mock()
        tool_call_chunk.model_dump.return_value = {
            "id":
            "resp_1",
            "choices": [{
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_weather",
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"city": "Hangzhou"}'
                        },
                    }]
                },
                "finish_reason": "tool_calls"
            }],
            "usage":
            None,
        }

        async def mock_stream():
            yield reasoning_chunk
            yield tool_call_chunk

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_stream())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = [r async for r in model.generate_async(request, stream=True)]

        final_content = responses[-1].content
        thought_parts = [part for part in final_content.parts if part.thought]
        assert [part.text for part in thought_parts] == ["I should call get_weather."]

        next_request = _request(
            [Content(parts=[Part.from_text(text="杭州天气?")], role="user"), final_content],
            config=GenerateContentConfig(tools=[_weather_tool()]),
        )
        assistant_message = next(m for m in model._format_messages(next_request) if m["role"] == "assistant")
        assert assistant_message["reasoning_content"] == "I should call get_weather."
        assert assistant_message["tool_calls"][0]["function"]["name"] == "get_weather"

    @pytest.mark.asyncio
    async def test_streaming_reports_finish_reason(self):
        """The terminal chunk's finish_reason reaches the final response."""
        model = _model()
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])

        content_chunk = Mock()
        content_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "content": "hello"
                },
                "finish_reason": None
            }],
            "usage": None,
        }
        finish_chunk = Mock()
        finish_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {},
                "finish_reason": "length"
            }],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "total_tokens": 3
            },
        }

        async def mock_stream():
            yield content_chunk
            yield finish_chunk

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_stream())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for r in model.generate_async(request, stream=True):
                responses.append(r)

        final = [r for r in responses if not r.partial][-1]
        assert final.finish_reason == GenaiFinishReason.MAX_TOKENS
        assert final.finish_reason_raw == "length"

    @pytest.mark.asyncio
    async def test_streaming_extracts_provider_metadata_from_first_chunk(self):
        """Provider metadata is extracted once from the first stream chunk."""

        def extract_metadata(response_data):
            marker = response_data.get("venusMarker")
            if not marker:
                return None
            return {"venus_marker": {"span_id": marker["spanId"]}}

        model = _model(response_metadata_extractor=extract_metadata)
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])

        content_chunk = Mock()
        content_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "content": "hello"
                },
                "finish_reason": "stop",
            }],
            "usage": None,
            "venusMarker": {
                "spanId": "9d3e43a402a76a5b"
            },
        }
        usage_chunk = Mock()
        usage_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
            },
            "venusMarker": {
                "spanId": "9d3e43a402a76a5b"
            },
        }

        async def mock_stream():
            yield content_chunk
            yield usage_chunk

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_stream())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for response in model.generate_async(request, stream=True):
                responses.append(response)

        final_response = next(response for response in responses if not response.partial)
        assert final_response.custom_metadata == {
            "stream_complete": True,
            "provider_response_metadata": {
                "venus_marker": {
                    "span_id": "9d3e43a402a76a5b"
                }
            },
        }

    @pytest.mark.asyncio
    async def test_streaming_keeps_metadata_from_earlier_chunk(self):
        """A later usage-only chunk without metadata must not drop earlier fields."""

        def extract_metadata(response_data):
            marker = response_data.get("venusMarker")
            if not marker:
                return None
            return {"venus_marker": {"span_id": marker["spanId"]}}

        model = _model(response_metadata_extractor=extract_metadata)
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])

        content_chunk = Mock()
        content_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "content": "hello"
                },
                "finish_reason": "stop",
            }],
            "usage": None,
            "venusMarker": {
                "spanId": "early-span"
            },
        }
        usage_chunk = Mock()
        usage_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
            },
        }

        async def mock_stream():
            yield content_chunk
            yield usage_chunk

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_stream())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for response in model.generate_async(request, stream=True):
                responses.append(response)

        final_response = next(response for response in responses if not response.partial)
        assert final_response.custom_metadata == {
            "stream_complete": True,
            "provider_response_metadata": {
                "venus_marker": {
                    "span_id": "early-span"
                }
            },
        }

    @pytest.mark.asyncio
    async def test_responses_streaming_keeps_metadata_from_earlier_event(self):
        """Responses stream merges metadata even if response.completed lacks it."""

        def extract_metadata(response_data):
            marker = response_data.get("venusMarker")
            if not marker:
                return None
            return {"venus_marker": {"span_id": marker["spanId"]}}

        model = _model(use_responses_api=True, response_metadata_extractor=extract_metadata)
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])

        async def stream_events():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_meta",
                },
                "venusMarker": {
                    "spanId": "responses-span"
                },
            }
            yield {"type": "response.output_text.delta", "delta": "hello"}
            yield {
                "type": "response.completed",
                "response": {
                    "id":
                    "resp_meta",
                    "status":
                    "completed",
                    "output": [{
                        "type": "message",
                        "role": "assistant",
                        "content": [{
                            "type": "output_text",
                            "text": "hello"
                        }],
                    }],
                },
            }

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.responses.create = AsyncMock(return_value=stream_events())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for response in model.generate_async(request, stream=True):
                responses.append(response)

        final_response = next(response for response in responses if not response.partial)
        assert final_response.custom_metadata["provider_response_metadata"] == {
            "venus_marker": {
                "span_id": "responses-span"
            }
        }

    @pytest.mark.asyncio
    async def test_streaming_skips_extractor_after_first_nonempty(self):
        """Later chunks must not rerun the extractor once metadata is found."""
        calls = {"count": 0}

        def extract_metadata(response_data):
            calls["count"] += 1
            marker = response_data.get("venusMarker")
            if not marker:
                return None
            return {"venus_marker": {"span_id": marker["spanId"]}}

        model = _model(response_metadata_extractor=extract_metadata)
        request = _request([Content(parts=[Part.from_text(text="hi")], role="user")])

        first_chunk = Mock()
        first_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [{
                "delta": {
                    "content": "hello"
                },
                "finish_reason": "stop",
            }],
            "usage": None,
            "venusMarker": {
                "spanId": "first-span"
            },
        }
        later_chunk = Mock()
        later_chunk.model_dump.return_value = {
            "id": "resp_1",
            "choices": [],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
            },
            "venusMarker": {
                "spanId": "later-span"
            },
        }

        async def mock_stream():
            yield first_chunk
            yield later_chunk

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=mock_stream())
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for response in model.generate_async(request, stream=True):
                responses.append(response)

        final_response = next(response for response in responses if not response.partial)
        assert final_response.custom_metadata["provider_response_metadata"] == {
            "venus_marker": {
                "span_id": "first-span"
            }
        }
        assert calls["count"] == 1

    @pytest.mark.asyncio
    async def test_streaming_null_response_raises(self):
        """Null response from API raises ValueError wrapped in error response."""
        model = _model()
        content = Content(parts=[Part.from_text(text="hi")], role="user")
        request = _request([content])

        with patch.object(model, "_create_async_client") as mock_factory:
            mock_client = AsyncMock()
            mock_client.chat.completions.create = AsyncMock(return_value=None)
            mock_client.close = AsyncMock()
            mock_factory.return_value = mock_client

            responses = []
            async for r in model.generate_async(request, stream=True):
                responses.append(r)

            assert any(r.error_code == "STREAMING_ERROR" for r in responses)

    @pytest.mark.asyncio
    async def test_add_tools_to_prompt_function_response_as_user(self):
        """With add_tools_to_prompt, function responses appear as user messages."""
        model = _model(add_tools_to_prompt=True)
        fr = FunctionResponse(name="search", response={"result": "ok"})
        part = Part(function_response=fr)
        tool_content = Content(parts=[part], role="user")
        user_content = Content(parts=[Part.from_text(text="done")], role="user")
        config = GenerateContentConfig()
        request = _request([tool_content, user_content], config=config)
        msgs = model._format_messages(request)
        user_msgs = [m for m in msgs if m.get("role") == "user"]
        assert any("invoke search" in str(m.get("content", "")) for m in user_msgs)


# ---------------------------------------------------------------------------
# init edge cases
# ---------------------------------------------------------------------------


class TestInitEdgeCases:
    """Edge cases for __init__."""

    def test_invalid_tool_prompt_type_raises(self):
        """Non-string, non-ToolPrompt type raises ValueError."""
        with pytest.raises(ValueError, match="tool_prompt must be a string or ToolPrompt class"):
            OpenAIModel(model_name="gpt-4", api_key="key", tool_prompt=12345)

    def test_with_generate_content_config(self):
        """Default generate_content_config is stored."""
        cfg = GenerateContentConfig(temperature=0.1)
        model = _model(generate_content_config=cfg)
        assert model.generate_content_config.temperature == 0.1

    def test_organization_stored(self):
        """Organization kwarg is stored."""
        model = _model(organization="org-123")
        assert model.organization == "org-123"
