# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""OpenAI model implementation module.

This module provides the OpenAIModel class which implements the BaseModel interface
for interacting with OpenAI's API. It supports both streaming and non-streaming
responses, tool calls, and various OpenAI-specific features.
"""

import asyncio
import base64
import copy
import functools
import inspect
import json
import uuid
from enum import Enum
from typing import Any
from typing import AsyncGenerator
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing_extensions import override

import httpx
import openai
from openai.types.responses import ResponseCreateParams
from pydantic import BaseModel

from trpc_agent_sdk.common import check_enum
from trpc_agent_sdk.context import InvocationContext
from trpc_agent_sdk.log import logger
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import FinishReason as GenaiFinishReason
from trpc_agent_sdk.types import FunctionResponse
from trpc_agent_sdk.types import GenerateContentConfig
from trpc_agent_sdk.types import GenerateContentResponseUsageMetadata
from trpc_agent_sdk.types import Part
from trpc_agent_sdk.types import Schema
from trpc_agent_sdk.types import Tool
from trpc_agent_sdk.utils import genai_schema_to_json_schema
from trpc_agent_sdk.utils import json_loads_repair

from . import _constants as const
from ._llm_model import LLMModel
from ._llm_request import LlmRequest
from ._llm_response import LlmResponse
from ._registry import register_model
from ._httpx_client import BaseHttpClientProvider
from ._httpx_client import HttpClientProviderFactory
from ._httpx_client import temporary_http_client_provider_factory
from .openai_adapter import get_openai_adapter
from .tool_prompt import ToolPromptFactory
from .tool_prompt import get_factory
from .tool_prompt import ToolPrompt

_HTTPCORE2_ATHROW_ERROR = "generator didn't stop after athrow"
_HTTP_BODY_DRAIN_TIMEOUT_S = 2.0
ResponseMetadataExtractor = Callable[[dict[str, Any]], Optional[dict[str, Any]]]


def _is_httpx2_response(http_response: Any) -> bool:
    """Return True when the streaming body is an httpx2 Response."""
    module = getattr(type(http_response), "__module__", "") or ""
    return module.startswith("httpx2")


async def _read_http_iterator_to_end(iterator: Any) -> None:
    try:
        while True:
            await iterator.__anext__()
    except StopAsyncIteration:
        return


def _drain_task_succeeded(task: asyncio.Task) -> bool:
    if task.cancelled():
        return False
    return task.exception() is None


async def _await_drain_task(held: dict[str, Any], timeout: float | None = None) -> bool:
    """Continue (or start) draining the held iterator without cancelling it."""
    iterator = held.get("iterator")
    if iterator is None:
        return True
    task = held.get("drain_task")
    if task is None:
        task = asyncio.create_task(_read_http_iterator_to_end(iterator))
        held["drain_task"] = task
    elif task.done():
        return _drain_task_succeeded(task)
    try:
        if timeout is None:
            await task
            return True
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        return False
    except Exception:  # pylint: disable=broad-except
        logger.debug("Error draining HTTP body after SSE close", exc_info=True)
        return False


async def _aclose_async_iterator(iterator: Any) -> None:
    closer = getattr(iterator, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except RuntimeError as exc:
        if _HTTPCORE2_ATHROW_ERROR not in str(exc):
            raise
        logger.debug("Ignored httpcore2 stream close error", exc_info=True)
    except Exception:  # pylint: disable=broad-except
        logger.debug("Error closing HTTP body iterator", exc_info=True)


async def _call_maybe_awaitable(func: Any, *args: Any, **kwargs: Any) -> None:
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        await result


def _patch_stream_response_to_drain_http_body(stream: Any) -> None:
    """Drain leftover HTTP bytes before httpx2 closes a paused SSE body.

    openai 3.x ``AsyncStream.__stream__`` breaks at ``[DONE]`` and then calls
    ``response.aclose()``. That closes the connection while
    ``PoolByteStream.__aiter__`` is still paused at ``yield`` and the inner
    HTTP/1.1 generator is awaiting the chunked terminator. httpcore2's nested
    ``safe_async_iterate`` then fails with ``generator didn't stop after
    athrow()`` when those generators are later finalized.

    Only httpx2 responses are wrapped. openai 1.x/2.x (httpx) keep the original
    close path. If leftover bytes do not arrive in time, close the TCP
    connection first so the iterator can finish on EOF instead of athrow-ing a
    paused generator.
    """
    if stream is None:
        return
    http_response = getattr(stream, "response", None)
    orig_aiter_raw = getattr(http_response, "aiter_raw", None)
    orig_aclose = getattr(http_response, "aclose", None)
    if http_response is None or orig_aiter_raw is None or orig_aclose is None:
        return
    if not _is_httpx2_response(http_response):
        return
    if getattr(http_response, "_trpc_drain_on_close", False):
        return

    held: dict[str, Any] = {
        "iterator": None,
        "closing": False,
        "drain_task": None,
        "tcp_closed": False,
    }

    async def _join_drain() -> None:
        task = held.get("drain_task")
        # httpx2 Response.aiter_raw() calls self.aclose() in its finally
        # block. That re-enters this wrapper from the drain task itself;
        # joining would deadlock on asyncio.shield(drain_task).
        if task is None or task is asyncio.current_task():
            return
        try:
            await asyncio.shield(task)
        except Exception:  # pylint: disable=broad-except
            logger.debug("Error joining HTTP body drain", exc_info=True)

    async def _close_http_body(*,
                               always_tcp_close: bool,
                               aclose_args: tuple = (),
                               aclose_kwargs: Optional[Dict[str, Any]] = None) -> None:
        """Drain leftover bytes once, then close. Followers join the leader."""
        aclose_kwargs = aclose_kwargs or {}
        leader = not held["closing"]
        held["closing"] = True
        iterator = held.get("iterator")

        if not leader:
            await _join_drain()
            if always_tcp_close and not held["tcp_closed"]:
                await _call_maybe_awaitable(orig_aclose, *aclose_args, **aclose_kwargs)
                held["tcp_closed"] = True
            return

        if iterator is not None:
            drained = await _await_drain_task(held, timeout=_HTTP_BODY_DRAIN_TIMEOUT_S)
            if not drained:
                try:
                    await _call_maybe_awaitable(orig_aclose, *aclose_args, **aclose_kwargs)
                except Exception:  # pylint: disable=broad-except
                    logger.debug("Error closing HTTP response after hung SSE drain", exc_info=True)
                held["tcp_closed"] = True
                await _await_drain_task(held, timeout=None)
            await _aclose_async_iterator(iterator)
            if held.get("iterator") is iterator:
                held["iterator"] = None
                held["drain_task"] = None

        if always_tcp_close and not held["tcp_closed"]:
            await _call_maybe_awaitable(orig_aclose, *aclose_args, **aclose_kwargs)
            held["tcp_closed"] = True

    async def aiter_raw(chunk_size: int | None = None) -> AsyncGenerator[bytes, None]:
        inner = orig_aiter_raw() if chunk_size is None else orig_aiter_raw(chunk_size)
        iterator = inner.__aiter__()
        held["iterator"] = iterator
        try:
            while True:
                yield await iterator.__anext__()
        except StopAsyncIteration:
            return
        except GeneratorExit:
            await _close_http_body(always_tcp_close=False)
            raise
        finally:
            if not held["closing"]:
                await _aclose_async_iterator(iterator)
                if held.get("iterator") is iterator:
                    held["iterator"] = None
                    held["drain_task"] = None

    async def aclose(*args: Any, **kwargs: Any) -> None:
        await _close_http_body(always_tcp_close=True, aclose_args=args, aclose_kwargs=kwargs)

    try:
        http_response.aiter_raw = aiter_raw
        http_response.aclose = aclose
        http_response._trpc_drain_on_close = True
    except (AttributeError, TypeError):
        logger.debug("Unable to wrap OpenAI HTTP stream close path", exc_info=True)


async def _aclose_openai_stream(stream: Any) -> None:
    """Close an OpenAI streaming response after the consumer finishes."""
    if stream is None:
        return
    closer = getattr(stream, "aclose", None) or getattr(stream, "close", None)
    if closer is None:
        return
    try:
        await _call_maybe_awaitable(closer)
    except RuntimeError as exc:
        if _HTTPCORE2_ATHROW_ERROR not in str(exc):
            raise
        logger.debug("Ignored httpcore2 stream close error", exc_info=True)


def _responses_create_parameters(client: Any) -> frozenset:
    """Return the parameter names accepted by ``client.responses.create``.

    The signature of ``responses.create`` is fixed for a given OpenAI SDK
    version, so the result is cached per ``responses`` resource *type* to
    avoid re-inspecting on every request.  Raises ``ValueError`` when the
    signature cannot be introspected.
    """
    return _responses_create_parameters_for_resource(type(client.responses))


@functools.lru_cache(maxsize=64)
def _responses_create_parameters_for_resource(resource_type: type) -> frozenset:
    try:
        return frozenset(inspect.signature(resource_type.create).parameters)
    except (TypeError, ValueError) as exc:
        raise ValueError("Unable to determine Responses logprobs support") from exc


class ToolCall(BaseModel):
    """Represents a tool call made by the model."""

    id: str
    name: str
    arguments: Dict[str, Any]
    thought_signature: Optional[str] = None


class FinishReason(str, Enum):
    """Reasons why model generation finished."""

    STOP = "stop"
    LENGTH = "length"
    ERROR = "error"
    TOOL_CALLS = const.TOOL_CALLS


# Mapping of OpenAI finish_reason strings to google-genai FinishReason values.
# Keep this aligned with ADK's `map_finish_reason` in
# reference/adk-python/src/google/adk/labs/openai/_openai_common.py.
_OPENAI_FINISH_REASON_TO_GENAI = {
    "stop": GenaiFinishReason.STOP,
    "tool_calls": GenaiFinishReason.STOP,
    "function_call": GenaiFinishReason.STOP,
    "length": GenaiFinishReason.MAX_TOKENS,
    "content_filter": GenaiFinishReason.SAFETY,
}


def _to_genai_finish_reason(raw: Optional[str]) -> Optional[GenaiFinishReason]:
    """Map an OpenAI-style finish reason to google-genai's enum."""
    if not raw:
        return None
    return _OPENAI_FINISH_REASON_TO_GENAI.get(str(raw).lower(), GenaiFinishReason.FINISH_REASON_UNSPECIFIED)


class ToolKey(str, Enum):
    """Tool keys for tool calls."""

    ID = "id"
    TYPE = "type"
    NAME = "name"
    FUNCTION = "function"
    ARGUMENTS = "arguments"
    THOUGHT_SIGNATURE = "thought_signature"
    PROVIDER_SPECIFIC_FIELDS = "provider_specific_fields"


class ApiParamsKey(str, Enum):
    """Tool keys for tool calls."""

    MODEL = const.MODEL
    MESSAGES = "messages"
    STREAM = "stream"
    MAX_TOKENS = "max_tokens"
    TEMPERATURE = "temperature"
    TOP_P = "top_p"
    STOP = "stop"
    TOOLS = "tools"
    TOOL_CHOICE = "tool_choice"
    STREAM_OPTS = "stream_options"
    INCLUDE_USAGE = "include_usage"
    # Additional OpenAI parameters for better configuration support
    FREQUENCY_PENALTY = "frequency_penalty"
    PRESENCE_PENALTY = "presence_penalty"
    SEED = "seed"
    LOGPROBS = "logprobs"
    TOP_LOGPROBS = "top_logprobs"
    N = "n"
    RESPONSE_FORMAT = "response_format"
    MAX_COMPLETION_TOKENS = "max_completion_tokens"
    REASONING_EFFORT = "reasoning_effort"
    PARALLEL_TOOL_CALLS = "parallel_tool_calls"
    PROMPT_CACHE_KEY = "prompt_cache_key"
    PROMPT_CACHE_RETENTION = "prompt_cache_retention"


_RESPONSES_INPUT_ITEMS = "responses_input_items"
_RESPONSES_LOGPROBS_REQUEST = "_trpc_responses_logprobs_request"


@register_model(model_name="OpenAIModel", supported_models=[r"gpt-.*", r"o1-.*", r"deepseek-.*", r"hy3-.*"])
class OpenAIModel(LLMModel):
    """OpenAI model implementation using the abstract model interface.

    This class provides integration with OpenAI's API, supporting features like:
    - Streaming and non-streaming responses
    - Tool/function calling (both native and via text prompts)
    - Vision API for image inputs
    - Default configuration via generate_content_config

    Args:
        model_name: The OpenAI model name (e.g., "gpt-4", "gpt-3.5-turbo")
        filters_name: Optional list of filter names to apply
        add_tools_to_prompt: If True, tools are added to the system prompt as text
                           instead of using OpenAI's native function calling
        tool_prompt: Tool prompt format to use when add_tools_to_prompt=True
                    (default: "xml")
        generate_content_config: Default configuration for all requests. This config
                                will be used as the base, with per-request configs
                                overriding specific fields. Useful for maintaining
                                consistent model behavior across multiple calls.
        use_responses_api: Use ``client.responses.create`` instead of Chat Completions.
                           Defaults to False for backward compatibility.
        responses_api_params: Optional Responses-only parameters such as ``store``,
                              ``reasoning``, ``include``, or ``truncation``. Typed as
                              the openai SDK's ``ResponseCreateParams`` and passed
                              through verbatim to ``responses.create``. The model,
                              input, and stream parameters remain managed by this class.
        response_metadata_extractor: Optional callback that extracts a small,
                                     JSON-serializable metadata dictionary from a
                                     provider response. The callback receives the full
                                     ``model_dump()`` dictionary and is responsible for
                                     reading any nested fields. For streams, it is
                                     called exactly once with the first event; providers
                                     must include their metadata in that event.
                                     Extracted values are attached to the final
                                     ``LlmResponse`` and trace.
        **kwargs: Additional arguments passed to parent LLMModel class
                 (e.g., api_key, base_url, etc.)

    Example:
        >>> # Create model with default config
        >>> default_config = GenerateContentConfig(
        ...     temperature=0.7,
        ...     max_output_tokens=1000,
        ...     top_p=0.9
        ... )
        >>> model = OpenAIModel(
        ...     model_name="gpt-4",
        ...     api_key="your-api-key",
        ...     generate_content_config=default_config
        ... )
        >>>
        >>> # Request without config uses defaults
        >>> request1 = LlmRequest(
        ...     contents=[Content(parts=[Part.from_text(text="Hello")])],
        ...     config=None  # Will use temperature=0.7, max_output_tokens=1000, etc.
        ... )
        >>>
        >>> # Request with partial config overrides specific fields
        >>> request2 = LlmRequest(
        ...     contents=[Content(parts=[Part.from_text(text="Hello")])],
        ...     config=GenerateContentConfig(temperature=0.3)  # Override only temperature
        ... )
    """

    def __init__(
        self,
        model_name: str,
        filters_name: Optional[list[str]] = None,
        add_tools_to_prompt: bool = False,
        tool_prompt: str = "xml",
        generate_content_config: Optional[GenerateContentConfig] = None,
        http_client_provider_factory: HttpClientProviderFactory = temporary_http_client_provider_factory,
        use_responses_api: bool = False,
        responses_api_params: Optional[ResponseCreateParams] = None,
        response_metadata_extractor: Optional[ResponseMetadataExtractor] = None,
        **kwargs,
    ):
        super().__init__(model_name, filters_name, **kwargs)
        self._adapter = get_openai_adapter(self._model_name, self._base_url)

        # Extract OpenAI-specific config
        self.organization: str = kwargs.get(const.ORGANIZATION, "")
        self.client_args = kwargs.get(const.CLIENT_ARGS, {})
        self.use_responses_api = use_responses_api
        self.responses_api_params = dict(responses_api_params or {})
        self._response_metadata_extractor = response_metadata_extractor
        reserved_response_params = {"model", "input", "stream"}.intersection(self.responses_api_params)
        if reserved_response_params:
            names = ", ".join(sorted(reserved_response_params))
            raise ValueError(f"responses_api_params cannot override managed parameters: {names}")
        # Allow callers to inject a tuned httpx client
        http_client_provider_factory = http_client_provider_factory or temporary_http_client_provider_factory
        self._http_client_provider: BaseHttpClientProvider = http_client_provider_factory()

        # Tool prompt configuration
        self.add_tools_to_prompt = add_tools_to_prompt
        self.tool_prompt = tool_prompt

        # The Responses API uses native function tools; prompt-injected tool
        # definitions (add_tools_to_prompt) are never forwarded, so tool calling
        # would silently break. Fail fast at construction instead of at runtime.
        if self.use_responses_api and self.add_tools_to_prompt:
            raise ValueError("use_responses_api=True is incompatible with add_tools_to_prompt=True: "
                             "the Responses API relies on native function tools, so prompt-injected "
                             "tool definitions would be ignored and tool calling would silently fail. "
                             "Disable add_tools_to_prompt when using the Responses API.")

        # Default generation config that can be overridden per request
        self.generate_content_config = generate_content_config
        # Optional hard cap for tool-response payload injected into model context.
        # Disabled by default; callers can opt in.
        self._tool_response_clip_chars = int(kwargs.get("tool_response_clip_chars", 0) or 0)

        # Validate tool_prompt parameter
        if isinstance(self.tool_prompt, str):
            # Validate that the string is registered in factory
            factory: ToolPromptFactory = get_factory()
            try:
                factory.create(self.tool_prompt)  # Test creation to validate
            except Exception as ex:  # pylint: disable=broad-except
                raise ValueError(f"Invalid tool_prompt string '{self.tool_prompt}': {ex}")
        elif not (isinstance(self.tool_prompt, type) and issubclass(self.tool_prompt, ToolPrompt)):
            raise ValueError(f"tool_prompt must be a string or ToolPrompt class, got {type(self.tool_prompt)}")

    def _refresh_adapter(self) -> None:
        """Refresh provider adapter after model or endpoint changes."""
        self._adapter = get_openai_adapter(self._model_name, self._base_url)

    def is_retriable_status_code(self, status_code: int) -> Optional[bool]:
        return status_code in {408, 409, 429} or status_code >= 500

    def _extract_provider_response_metadata(self, response_data: dict[str, Any]) -> dict[str, Any]:
        """Extract allowlisted provider metadata without affecting model calls."""
        extractor = self._response_metadata_extractor
        if extractor is None or not response_data:
            return {}
        try:
            metadata = extractor(response_data)
            if metadata is None:
                return {}
            if not isinstance(metadata, dict):
                logger.warning(
                    "response_metadata_extractor returned %s instead of dict; ignoring it",
                    type(metadata).__name__,
                )
                return {}
            # LlmResponse.custom_metadata must remain JSON serializable.
            json.dumps(metadata)
            return metadata
        except Exception:  # pylint: disable=broad-except
            logger.warning("Failed to extract provider response metadata", exc_info=True)
            return {}

    @staticmethod
    def _attach_provider_response_metadata(
        response: LlmResponse,
        metadata: dict[str, Any],
    ) -> LlmResponse:
        """Attach extracted metadata under a stable, provider-neutral namespace."""
        if not metadata:
            return response
        custom_metadata = dict(response.custom_metadata or {})
        custom_metadata[const.PROVIDER_RESPONSE_METADATA] = metadata
        response.custom_metadata = custom_metadata
        return response

    def is_retriable_exception(self, ex: Exception) -> bool:
        if isinstance(ex, httpx.TimeoutException):
            return True
        if isinstance(ex, openai.OpenAIError):
            return False
        return True

    @override
    def set_base_url(self, value: str) -> None:
        super().set_base_url(value)
        self._refresh_adapter()

    @override
    def set_model_name(self, value: str) -> None:
        super().set_model_name(value)
        self._refresh_adapter()

    def _create_async_client(self) -> openai.AsyncOpenAI:
        """Create a new async client instance."""

        # Disable httpx logging to prevent HTTP request logs
        import logging

        logging.getLogger("httpx").setLevel(logging.WARNING)

        client_args = self.client_args.copy()
        client_args["http_client"] = self._http_client_provider.create_http_client()

        return openai.AsyncOpenAI(
            api_key=self._api_key,
            max_retries=0,  # disable retries
            organization=self.organization,
            base_url=self._base_url,
            **client_args,
        )

    def _create_tool_prompt(self) -> ToolPrompt:
        """Create a tool prompt instance from the blueprint."""
        if isinstance(self.tool_prompt, str):
            # Get tool prompt from factory
            factory: ToolPromptFactory = get_factory()
            return factory.create(self.tool_prompt)
        return self.tool_prompt()

    def _get_part_thought_signature(self, part: Part) -> str:
        """Get thought_signature from Part as str; return dummy if missing.
        See https://ai.google.dev/gemini-api/docs/thought-signatures (Gemini 3+).
        """
        raw = getattr(part, "thought_signature", None)
        if not raw:
            return base64.b64encode(b"skip_thought_signature_validator").decode("utf-8")
        if isinstance(raw, bytes):
            return base64.b64encode(raw).decode("utf-8")
        return raw

    def _set_part_thought_signature(self, function_part: Part, thought_signature: Optional[str]) -> None:
        """Attach thought_signature to Part for next request.
        Store as bytes to match Part schema and avoid serialization warnings.
        """
        if not thought_signature:
            return
        sig = thought_signature
        try:
            setattr(
                function_part,
                "thought_signature",
                base64.b64decode(sig) if isinstance(sig, str) else sig,
            )
        except Exception:  # pylint: disable=broad-except
            setattr(
                function_part,
                "thought_signature",
                sig.encode("utf-8") if isinstance(sig, str) else sig,
            )

    def _request_thinking_state(self, request: LlmRequest) -> Optional[bool]:
        """Whether the caller turned thinking on, off, or left it alone.

        Returns ``True`` for explicitly on, ``False`` for explicitly off and
        ``None`` when nothing is configured, which leaves the provider default
        in charge (DeepSeek keeps thinking on). With ``thinking_config`` set the
        DeepSeek adapter rewrites ``extra_body.thinking`` from it, so that pair
        decides on its own; otherwise the spellings that reach the wire are
        ``extra_body.thinking.type`` (DeepSeek),
        ``chat_template_kwargs.thinking`` / ``enable_thinking`` (vLLM, SGLang)
        and a top-level ``enable_thinking`` (DashScope). Spellings that
        disagree resolve to off.
        """
        config = request.config
        thinking_config = config.thinking_config if config else None
        if thinking_config:
            return bool(thinking_config.include_thoughts and thinking_config.thinking_budget != 0)

        http_options = config.http_options if config else None
        extra_body = (http_options.extra_body if http_options else None) or {}
        template_kwargs = extra_body.get("chat_template_kwargs") or {}

        states: List[bool] = []
        thinking_type = (extra_body.get("thinking") or {}).get("type")
        if thinking_type == "enabled":
            states.append(True)
        elif thinking_type == "disabled":
            states.append(False)
        for toggle in (
                template_kwargs.get("thinking"),
                template_kwargs.get("enable_thinking"),
                extra_body.get("enable_thinking"),
        ):
            if toggle is True or toggle is False:
                states.append(toggle)

        if not states:
            return None
        return all(states)

    def _format_messages(self, request: LlmRequest) -> List[Dict[str, Any]]:
        """Format contents for OpenAI API as messages."""
        formatted_messages = []

        # The Responses API replays reasoning through reasoning items instead, so
        # only chat completions carry reasoning_content back. Reasoning the model
        # produced is replayed unless the caller explicitly turned thinking off;
        # the empty field for turns without reasoning is only needed once the
        # caller explicitly turned thinking on.
        thinking_state = self._request_thinking_state(request)
        preserve_reasoning = not self.use_responses_api and thinking_state is not False
        backfill_reasoning = preserve_reasoning and thinking_state is True

        # Add system message if provided in config
        system_text = ""
        if request.config and request.config.system_instruction:
            # Convert system_instruction to string if it's not already
            system_text = str(request.config.system_instruction)

        # Add tool prompt to system message if enabled and tools are available
        if self.add_tools_to_prompt and request.config and request.config.tools:
            tool_prompt = self._create_tool_prompt()
            tool_prompt_str = tool_prompt.build_prompt(request.config.tools)  # type: ignore
            if tool_prompt_str:
                if system_text:
                    system_text += f"\n\n{tool_prompt_str}"
                else:
                    system_text = tool_prompt_str

        # Add system message if we have any system content
        if system_text:
            request.config.system_instruction = system_text  # type: ignore
            formatted_messages.append({const.ROLE: const.SYSTEM, const.CONTENT: system_text})

        # Convert Contents to OpenAI message format
        for content in request.contents:
            # Determine role - map different roles for OpenAI compatibility
            role = content.role
            if role == const.MODEL:
                role = const.ASSISTANT  # OpenAI uses const.ASSISTANT instead of const.MODEL
            elif not role:
                # Default role based on content type
                role = const.USER  # Default to user if no role specified

            parts: list[Part] = content.parts  # type: ignore
            conditions_iter = [
                len(parts) == 1,
                parts[0].text,
                parts[0].function_call,
                parts[0].function_response,
                parts[0].code_execution_result,
                parts[0].executable_code,
                parts[0].inline_data,
            ]
            # Handle different content structures
            if all(conditions_iter):
                # Simple text message
                message = {const.ROLE: role, const.CONTENT: parts[0].text}
                formatted_messages.append(message)
            else:
                # Complex message with multiple parts or function calls/responses
                # Separate function responses from other content
                function_responses: list[FunctionResponse] = []
                text_parts = []
                reasoning_parts: list[str] = []
                image_parts = []
                tool_calls = []
                responses_input_items = []

                for part in parts:  # type: ignore
                    if part.thought:
                        if self.use_responses_api and part.thought_signature:
                            try:
                                raw = part.thought_signature
                                raw = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                                reasoning_item = json.loads(raw)
                                if isinstance(reasoning_item, dict) and reasoning_item.get("type") == "reasoning":
                                    responses_input_items.append(reasoning_item)
                            except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                                logger.warning("Ignoring invalid Responses reasoning item metadata")
                        # Reasoning is replayed on chat completions, on assistant
                        # turns only: thought parts never come from the caller.
                        if part.text and preserve_reasoning and role == const.ASSISTANT:
                            reasoning_parts.append(part.text)
                        continue
                    if part.text:
                        text_parts.append(part.text)
                    elif part.inline_data and part.inline_data.mime_type:
                        # Handle image data - convert to OpenAI vision format
                        base64_string = base64.b64encode(part.inline_data.data).decode("utf-8")  # type: ignore
                        data_uri = f"data:{part.inline_data.mime_type};base64,{base64_string}"
                        image_parts.append({"type": "image_url", "image_url": {"url": data_uri, "detail": "high"}})
                    elif part.function_call:
                        # Only convert function call to OpenAI tool call format if add_tools_to_prompt is disabled
                        if not self.add_tools_to_prompt:
                            function_args = part.function_call.args
                            if (isinstance(function_args, dict) and const.TOOL_CALL_ARGUMENT_ERRORS in function_args):
                                # The matching function response describes the
                                # parsing failure. Keep the historical call
                                # valid without exposing the internal envelope.
                                formatted_function_args = "{}"
                            elif isinstance(function_args, str):
                                formatted_function_args = function_args
                            else:
                                formatted_function_args = json.dumps(function_args, ensure_ascii=False)
                            tool_call = {
                                "id": getattr(part.function_call, "id", None) or f"call_{uuid.uuid4().hex[:24]}",
                                "type": "function",
                                "function": {
                                    "name": part.function_call.name,
                                    "arguments": formatted_function_args,
                                },
                            }
                            if self._adapter.should_include_thought_signature():
                                tool_call["thought_signature"] = self._get_part_thought_signature(part)
                            tool_calls.append(tool_call)
                        # If add_tools_to_prompt is enabled, skip tool calls (they're handled via text prompts)
                    elif part.function_response:
                        # Collect function responses to be added as separate tool messages
                        function_responses.append(part.function_response)
                    elif part.code_execution_result:
                        # Handle code execution results - add to text parts
                        execution_result = f"{part.code_execution_result.outcome.value}"
                        if part.code_execution_result.output:
                            execution_result += f": {part.code_execution_result.output}"
                        result_text = f"CODE EXECUTION RESULT(DON'T SHOW THIS TEXT): {execution_result}\n"
                        text_parts.append(result_text)
                    elif part.executable_code:
                        # Handle executable code - add to text parts
                        if part.executable_code.language:
                            language = part.executable_code.language.value.lower()
                            code_text = f"```{language}\n{part.executable_code.code}\n```"
                        else:
                            code_text = f"```text\n{part.executable_code.code}\n```"
                        text_parts.append(code_text)

                # Handle function responses - role depends on add_tools_to_prompt setting
                if self.add_tools_to_prompt:
                    # merge tool responses to correctly mach the qa pair
                    content = ""
                    for func_response in function_responses:
                        content += f"invoke {func_response.name}, get rsp: "
                        if isinstance(func_response.response, dict):
                            content += json.dumps(func_response.response, ensure_ascii=False)
                        else:
                            content += str(func_response.response)
                        content += "\n"
                    content = self._clip_tool_response_text(content, "tool_response_merged")
                    if len(content) > 0:
                        tool_message = {
                            const.ROLE: const.USER,
                            const.CONTENT: content,
                        }
                        formatted_messages.append(tool_message)
                else:
                    for func_response in function_responses:
                        # Standard tool message format for OpenAI API
                        raw_text = (json.dumps(func_response.response, ensure_ascii=False) if isinstance(
                            func_response.response, dict) else str(func_response.response))
                        clipped_text = self._clip_tool_response_text(
                            raw_text,
                            getattr(func_response, "name", "tool"),
                        )
                        tool_message = {
                            const.ROLE: const.TOOL,
                            const.TOOL_CALL_ID: getattr(func_response, "id", "unknown"),
                            const.CONTENT: clipped_text,
                        }
                        formatted_messages.append(tool_message)

                # Create the main message (assistant/user) if it has content, tool calls
                # or reasoning that has to be replayed
                if text_parts or image_parts or tool_calls or reasoning_parts:
                    message: dict = {const.ROLE: role}

                    # Handle content based on what we have
                    if image_parts or (text_parts and image_parts):
                        # Use array format for vision API when we have images
                        content_array = []

                        # Add text parts first
                        if text_parts:
                            content_array.append({"type": "text", "text": " ".join(text_parts)})

                        # Add image parts
                        content_array.extend(image_parts)

                        message[const.CONTENT] = content_array
                    elif text_parts:
                        # Simple text content when no images
                        message[const.CONTENT] = " ".join(text_parts)
                    else:
                        message[const.CONTENT] = ""  # Empty content if no text or tools

                    # Add tool calls if any (only when add_tools_to_prompt is disabled)
                    if tool_calls and not self.add_tools_to_prompt:
                        message[const.TOOL_CALLS] = tool_calls

                    if reasoning_parts:
                        message[const.REASONING_CONTENT] = "".join(reasoning_parts)
                    elif backfill_reasoning and role == const.ASSISTANT:
                        # Thinking providers want the field on every assistant
                        # message, including turns the model answered without
                        # reasoning.
                        message[const.REASONING_CONTENT] = ""

                    if responses_input_items:
                        message[_RESPONSES_INPUT_ITEMS] = responses_input_items

                    formatted_messages.append(message)
                elif responses_input_items:
                    # Pure-reasoning turn: the assistant emitted only thought
                    # parts with no text, image, or tool call.  We must still
                    # emit a message so that the collected Responses reasoning
                    # items are not silently dropped from conversation history.
                    message = {const.ROLE: role, const.CONTENT: "", _RESPONSES_INPUT_ITEMS: responses_input_items}
                    formatted_messages.append(message)

        # Validate and fix message sequence for OpenAI compatibility
        return self._validate_and_fix_openai_messages(formatted_messages)

    def _validate_and_fix_openai_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Validate and fix message sequence to ensure OpenAI compatibility.

        OpenAI requires that assistant messages with tool_calls are immediately
        followed by tool messages responding to each tool_call_id.

        Args:
            messages: List of formatted messages

        Returns:
            List of validated and potentially fixed messages
        """
        if not messages:
            return messages

        fixed_messages = []
        pending_tool_calls = []  # Track tool calls that need responses

        for message in messages:
            role = message.get(const.ROLE, "")

            if role == const.ASSISTANT:
                # Check if this assistant message has tool_calls
                tool_calls = message.get(const.TOOL_CALLS, [])

                if tool_calls:
                    # If there are pending tool calls from a previous assistant message,
                    # we need to add dummy tool responses first
                    if pending_tool_calls:
                        logger.warning("Adding dummy tool responses for %s pending tool calls", len(pending_tool_calls))
                        for pending_call in pending_tool_calls:
                            dummy_response = {
                                const.ROLE: const.TOOL,
                                const.TOOL_CALL_ID: pending_call["id"],
                                const.CONTENT: json.dumps({
                                    "status": "completed",
                                    "note": "Tool call completed by system"
                                }),
                            }
                            fixed_messages.append(dummy_response)

                    # Add the current assistant message
                    fixed_messages.append(message)

                    # Update pending tool calls
                    pending_tool_calls = tool_calls
                else:
                    # Assistant message without tool calls
                    if pending_tool_calls:
                        # Need to add dummy responses for pending tool calls
                        logger.warning(
                            "Adding dummy tool responses for %s pending tool calls before assistant message",
                            len(pending_tool_calls),
                        )
                        for pending_call in pending_tool_calls:
                            dummy_response = {
                                const.ROLE: const.TOOL,
                                const.TOOL_CALL_ID: pending_call["id"],
                                const.CONTENT: json.dumps({
                                    "status": "completed",
                                    "note": "Tool call completed by system"
                                }),
                            }
                            fixed_messages.append(dummy_response)
                        pending_tool_calls = []

                    # Add the assistant message
                    fixed_messages.append(message)

            elif role == const.TOOL:
                # Tool message - remove matching tool call from pending
                tool_call_id = message.get(const.TOOL_CALL_ID)
                if tool_call_id and pending_tool_calls:
                    # Remove the matching pending tool call
                    pending_tool_calls = [tc for tc in pending_tool_calls if tc["id"] != tool_call_id]

                fixed_messages.append(message)

            else:
                # User or system message
                if pending_tool_calls:
                    # Add dummy responses for any pending tool calls before user/system message
                    logger.warning(
                        "Adding dummy tool responses for %s pending tool calls before %s message",
                        len(pending_tool_calls),
                        role,
                    )
                    for pending_call in pending_tool_calls:
                        dummy_response = {
                            const.ROLE: const.TOOL,
                            const.TOOL_CALL_ID: pending_call["id"],
                            const.CONTENT: json.dumps({
                                "status": "completed",
                                "note": "Tool call completed by system"
                            }),
                        }
                        fixed_messages.append(dummy_response)
                    pending_tool_calls = []

                fixed_messages.append(message)

        # Handle any remaining pending tool calls at the end
        if pending_tool_calls:
            logger.warning("Adding dummy tool responses for %s remaining pending tool calls", len(pending_tool_calls))
            for pending_call in pending_tool_calls:
                dummy_response = {
                    const.ROLE: const.TOOL,
                    const.TOOL_CALL_ID: pending_call["id"],
                    const.CONTENT: json.dumps({
                        "status": "completed",
                        "note": "Tool call completed by system"
                    }),
                }
                fixed_messages.append(dummy_response)

        return fixed_messages

    def _parse_finish_reason(self, finish_reason: str) -> FinishReason:
        """Convert OpenAI finish reason to our enum."""
        if not check_enum(finish_reason, FinishReason):
            return FinishReason.ERROR
        return FinishReason(finish_reason)

    def _verify_text_content_in_delta_response(self, response: dict) -> bool:
        """Verify if the text content exists in the streaming response.

        Args:
            response (`dict`):
                The JSON-format response (After calling `model_dump` function)

        Returns:
            `bool`: If the text content exists and is not empty
        """
        choices: list[dict] = response.get(const.CHOICES, [{}])
        # Handle case where choices could be None (e.g., DeepSeek thinking events)
        if choices is None or not choices:
            return False
        delta: dict = choices[0].get(const.DELTA, {})
        if delta is None:
            return False

        # Check if regular content exists and is not None/empty
        content = delta.get(const.CONTENT)
        has_content = content is not None and content != ""

        # Check if reasoning content exists and is not None/empty
        reasoning_content = delta.get(const.REASONING_CONTENT)
        has_reasoning_content = reasoning_content is not None and reasoning_content != ""

        # Return True if either regular content or reasoning content exists
        return has_content or has_reasoning_content

    def _is_thinking_event(self, response: dict) -> bool:
        """Check if this is a thinking event from the model.

        Args:
            response (`dict`): The JSON-format response

        Returns:
            `bool`: True if this is a thinking event
        """
        return (response.get("object", "") == "stream_server.event"
                and response.get("event", {}).get("name", "") == "thinking")

    def _set_thinking(self, request: LlmRequest, http_options: dict):
        """Set thinking parameters from request config."""
        # Check if thinking config is available in the request
        if not request.config or not request.config.thinking_config:
            return

        thinking_config = request.config.thinking_config

        if self._adapter.apply_thinking(request, http_options):
            return

        # Only set thinking parameters if include_thoughts is True
        if not thinking_config.include_thoughts:
            return

        if "extra_body" not in http_options:
            http_options["extra_body"] = {}
        processed_extra_body = http_options["extra_body"]

        # Enable thinking
        processed_extra_body[const.THINKING_ENABLED] = True

        # Set thinking budget if specified
        if thinking_config.thinking_budget is not None:
            max_output_tokens = request.config.max_output_tokens or 0
            if not max_output_tokens:
                raise ValueError("max_output_tokens must be set when thinking is enabled")

            # Handle different thinking budget values
            if thinking_config.thinking_budget == 0:
                # 0 means disabled, so don't enable thinking
                processed_extra_body[const.THINKING_ENABLED] = False
                return
            elif thinking_config.thinking_budget == -1:
                # -1 means automatic, let the model decide
                # Don't set thinking_tokens, let the model use its default
                pass
            elif thinking_config.thinking_budget > 0:
                # Positive value means specific token budget
                if thinking_config.thinking_budget <= max_output_tokens:
                    processed_extra_body[const.THINKING_TOKENS] = thinking_config.thinking_budget
                else:
                    raise ValueError(f"thinking_budget: {thinking_config.thinking_budget} "
                                     f"must be between 1024 and {max_output_tokens}")
            else:
                raise ValueError(f"Invalid thinking_budget value: {thinking_config.thinking_budget}. "
                                 "Must be 0 (disabled), -1 (automatic), or positive integer.")

    def _get_thinking_state(self, response: dict) -> int:
        """Get the thinking state from a thinking event.

        Args:
            response (`dict`): The JSON-format response

        Returns:
            `int`: The thinking state (0=start, 2=end, -1=not a thinking event)
        """
        if self._is_thinking_event(response):
            return response.get("event", {}).get("state", -1)
        return -1

    def _process_tool_call_delta(self, tool_call_delta: dict, accumulated_tool_calls: list[dict]) -> None:
        """Process a single tool call delta and update accumulated tool calls.

        Args:
            tool_call_delta (`dict`): The tool call delta to process
            accumulated_tool_calls (`list`): The list of accumulated tool calls
        """
        # Get the index of the tool call, handle None case
        index = tool_call_delta.get(const.INDEX, 0)
        if index is None:
            index = 0

        # Ensure we have enough slots in accumulated_tool_calls
        while len(accumulated_tool_calls) <= index:
            accumulated_tool_calls.append({
                ToolKey.ID: "",
                ToolKey.TYPE: ToolKey.FUNCTION,
                ToolKey.FUNCTION: {
                    ToolKey.NAME: "",
                    ToolKey.ARGUMENTS: ""
                },
                ToolKey.THOUGHT_SIGNATURE: "",
            })

        # Capture thought_signature from delta or provider_specific_fields for next-round pass-through
        thought_sig = tool_call_delta.get(ToolKey.THOUGHT_SIGNATURE)
        if not thought_sig and isinstance(tool_call_delta.get(ToolKey.PROVIDER_SPECIFIC_FIELDS), dict):
            thought_sig = tool_call_delta[ToolKey.PROVIDER_SPECIFIC_FIELDS].get(ToolKey.THOUGHT_SIGNATURE)
        if thought_sig:
            accumulated_tool_calls[index][ToolKey.THOUGHT_SIGNATURE] = thought_sig

        # Update the tool call with new information, preserving existing data
        # Only update if the field exists and is not None in the delta
        # For ID, preserve existing value if delta contains None or empty string (handles streaming inconsistencies)
        if ToolKey.ID in tool_call_delta:
            delta_id = tool_call_delta[ToolKey.ID]
            if delta_id is not None and delta_id != "":
                accumulated_tool_calls[index][ToolKey.ID] = delta_id
            # If tool_call_delta[ToolKey.ID] is None or empty string, keep the existing ID value

        if ToolKey.FUNCTION in tool_call_delta:
            function_delta = tool_call_delta[ToolKey.FUNCTION]
            if (ToolKey.NAME in function_delta and function_delta[ToolKey.NAME] is not None
                    and function_delta[ToolKey.NAME] != ""):
                accumulated_tool_calls[index][ToolKey.FUNCTION][ToolKey.NAME] = function_delta[ToolKey.NAME]
            # If function_delta[ToolKey.NAME] is None or empty, keep the existing name value
            if ToolKey.ARGUMENTS in function_delta and function_delta[ToolKey.ARGUMENTS] is not None:
                accumulated_tool_calls[index][ToolKey.FUNCTION][ToolKey.ARGUMENTS] += function_delta[ToolKey.ARGUMENTS]

    @staticmethod
    def _build_usage_metadata(usage_data: dict) -> GenerateContentResponseUsageMetadata:
        """Build ``GenerateContentResponseUsageMetadata`` from Chat Completions usage.

        Uses the Chat Completions naming (``prompt_tokens`` / ``completion_tokens``
        / ``*_tokens_details``). Responses API payloads use different field names
        and are handled by ``_build_responses_usage_metadata``.
        ``cache_read_input_tokens`` prefers Anthropic/LiteLLM-style top-level fields;
        falls back to OpenAI-style ``prompt_tokens_details.cached_tokens``.
        """
        completion_details = usage_data.get("completion_tokens_details") or {}
        cache_read = usage_data.get("cache_read_input_tokens")
        if cache_read is None:
            details = usage_data.get("prompt_tokens_details")
            cache_read = details.get("cached_tokens") if isinstance(details, dict) else None
        return GenerateContentResponseUsageMetadata(
            prompt_token_count=usage_data.get("prompt_tokens", 0),
            candidates_token_count=usage_data.get("completion_tokens", 0),
            thoughts_token_count=completion_details.get("reasoning_tokens"),
            total_token_count=usage_data.get("total_tokens", 0),
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=usage_data.get("cache_creation_input_tokens"),
        )

    @staticmethod
    def _build_responses_usage_metadata(usage_data: dict) -> GenerateContentResponseUsageMetadata:
        """Build usage metadata from a Responses API usage payload.

        The Responses API reports ``input_tokens`` / ``output_tokens`` /
        ``total_tokens`` with ``input_tokens_details`` / ``output_tokens_details``
        — distinct from the Chat Completions ``prompt_tokens`` / ``completion_tokens``
        naming — so this keeps the two API dialects from bleeding into each other.
        """
        output_details = usage_data.get("output_tokens_details") or {}
        input_details = usage_data.get("input_tokens_details") or {}
        cached_tokens = input_details.get("cached_tokens") if isinstance(input_details, dict) else None
        return GenerateContentResponseUsageMetadata(
            prompt_token_count=usage_data.get("input_tokens", 0),
            candidates_token_count=usage_data.get("output_tokens", 0),
            thoughts_token_count=output_details.get("reasoning_tokens") if isinstance(output_details, dict) else None,
            total_token_count=usage_data.get("total_tokens", 0),
            cache_read_input_tokens=cached_tokens,
            cache_creation_input_tokens=None,
        )

    def _process_usage(self, chunk_dict: dict) -> Optional[GenerateContentResponseUsageMetadata]:
        """Extract usage metadata from a streaming chunk dict."""
        usage_data = chunk_dict.get(const.USAGE)
        return self._build_usage_metadata(usage_data) if usage_data is not None else None

    def _process_responses_usage(self, response_dict: dict) -> Optional[GenerateContentResponseUsageMetadata]:
        """Extract usage metadata from a Responses API payload."""
        usage_data = response_dict.get(const.USAGE)
        return self._build_responses_usage_metadata(usage_data) if usage_data is not None else None

    def _process_chunk_without_content(
        self, chunk_dict: dict, accumulated_tool_calls: list[dict]
    ) -> tuple[Optional[FinishReason], Optional[GenerateContentResponseUsageMetadata], dict[int, str]]:
        """Process a chunk that doesn't contain content.

        Args:
            chunk_dict (`dict`): The chunk dictionary to process
            accumulated_tool_calls (`list`): The list of accumulated tool calls

        Returns:
            Tuple of (finish_reason, usage_metadata, delta_arguments).
            delta_arguments maps tool index to this chunk's argument delta string.
        """
        choices = chunk_dict.get(const.CHOICES, [{}])
        # Handle case where choices could be None (e.g., DeepSeek thinking events)
        if choices is None or not choices:
            # Return early with only usage data if available
            usage = self._process_usage(chunk_dict)
            return None, usage, {}
        choice: dict = choices[0]

        delta: dict = choice.get(const.DELTA, {})
        if delta is None:
            return None, None, {}

        finish_reason = None

        # Handle finish reason
        if choice.get(const.FINISH_REASON):
            finish_reason = self._parse_finish_reason(choice[const.FINISH_REASON])

        # Handle usage
        usage = self._process_usage(chunk_dict)

        # Handle tool calls in chunks without content (this is where streaming tool calls happen)
        tool_calls_data = delta.get(const.TOOL_CALLS)

        # Track delta arguments from this chunk
        delta_arguments: dict[int, str] = {}

        if tool_calls_data and tool_calls_data is not None:
            for tool_call_delta in tool_calls_data:
                if tool_call_delta is None:
                    continue
                try:
                    # Extract delta arguments before processing (for delta mode)
                    index = tool_call_delta.get(const.INDEX, 0) or 0
                    function_delta = tool_call_delta.get(ToolKey.FUNCTION, {})
                    if function_delta and ToolKey.ARGUMENTS in function_delta:
                        delta_arg = function_delta.get(ToolKey.ARGUMENTS)
                        if delta_arg is not None:
                            delta_arguments[index] = delta_arg

                    self._process_tool_call_delta(tool_call_delta, accumulated_tool_calls)
                except Exception as ex:  # pylint: disable=broad-except
                    logger.error("Error processing tool call delta: %s", ex)
                    continue

        return finish_reason, usage, delta_arguments

    def _parse_tool_call_arguments(self, raw_arguments: Any) -> Dict[str, Any]:
        """Normalize provider tool-call arguments into a dictionary.

        Strict JSON parsing is attempted first. Malformed JSON is repaired only
        after the complete provider response has been collected. If repair
        cannot produce an object, an internal envelope preserves the original
        parsing error for ``BaseTool`` to return without invoking the tool
        implementation.

        Args:
            raw_arguments: Raw arguments supplied by the model provider.

        Returns:
            Parsed arguments or an internal invalid-arguments envelope.
        """
        if raw_arguments is None or raw_arguments == "":
            return {}
        if isinstance(raw_arguments, dict):
            return raw_arguments
        if not isinstance(raw_arguments, str):
            return {
                const.TOOL_CALL_ARGUMENT_ERRORS: {
                    "raw_arguments":
                    str(raw_arguments),
                    "json_error": ("Tool arguments must be a JSON object or a JSON object "
                                   f"string, got {type(raw_arguments).__name__}."),
                },
            }
        if not raw_arguments.strip():
            return {}

        original_error: Optional[json.JSONDecodeError] = None
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError as ex:
            original_error = ex
            try:
                arguments = json_loads_repair(raw_arguments)
            except json.JSONDecodeError as repair_error:
                logger.warning("Failed to repair tool-call arguments: %s", repair_error)
                arguments = None

        if isinstance(arguments, dict):
            return arguments

        if original_error is not None:
            error_message = str(original_error)
        else:
            error_message = ("Tool arguments must be a JSON object, "
                             f"got {type(arguments).__name__}.")

        return {
            const.TOOL_CALL_ARGUMENT_ERRORS: {
                "raw_arguments": raw_arguments,
                "json_error": error_message,
            },
        }

    def _create_complete_tool_calls(self, accumulated_tool_calls: list[dict]) -> Optional[List[ToolCall]]:
        """Create tool calls from fully accumulated streaming data.

        Args:
            accumulated_tool_calls (`list`): The list of accumulated tool calls

        Returns:
            `Optional[List[ToolCall]]`: List of complete tool calls or None
        """
        if not accumulated_tool_calls:
            return None

        complete_tool_calls = []
        for i, tool_call_data in enumerate(accumulated_tool_calls):
            # Only create ToolCall if we have complete data
            function_map: dict = tool_call_data.get(ToolKey.FUNCTION, {})

            # Check if we have the essential fields (name and arguments)
            has_name = ToolKey.NAME in function_map and function_map[ToolKey.NAME]
            has_arguments = ToolKey.ARGUMENTS in function_map

            if has_name and has_arguments:
                try:
                    arguments = self._parse_tool_call_arguments(function_map[ToolKey.ARGUMENTS])

                    # Handle missing or empty ID by generating a fallback
                    tool_call_id = tool_call_data.get(ToolKey.ID, "")
                    if not tool_call_id:
                        # Generate a fallback ID if missing
                        tool_call_id = f"call_{uuid.uuid4().hex[:24]}"
                        logger.warning("Generated fallback ID '%s' for tool call with missing ID", tool_call_id)

                    thought_sig = tool_call_data.get(ToolKey.THOUGHT_SIGNATURE) or None
                    logger.debug(
                        "Creating tool call: id=%s, name=%s, arguments=%s",
                        tool_call_id,
                        function_map[ToolKey.NAME],
                        arguments,
                    )
                    complete_tool_calls.append(
                        ToolCall(
                            id=tool_call_id,
                            name=function_map[ToolKey.NAME],
                            arguments=arguments,
                            thought_signature=thought_sig,
                        ))
                except Exception as ex:  # pylint: disable=broad-except
                    logger.warning(
                        "Failed to create complete tool call %s: %s, error: %s",
                        i,
                        tool_call_data,
                        ex,
                    )
                    continue

        return complete_tool_calls if complete_tool_calls else None

    def _create_streaming_tool_call_response(
        self,
        accumulated_tool_calls: list[dict],
        delta_arguments: Optional[dict[int, str]] = None,
        streaming_tool_names: Optional[set] = None,
    ) -> Optional[LlmResponse]:
        """Create a streaming tool call response with delta arguments.

        This method creates LlmResponse events for streaming tool call arguments,
        allowing real-time display of tool call arguments as they are generated.
        Only the delta (new content from this chunk) is included in the response.
        The agent layer is responsible for accumulating deltas.

        Args:
            accumulated_tool_calls: The accumulated tool calls so far (used to get name/id)
            delta_arguments: Dict mapping tool index to this chunk's delta arguments.
            streaming_tool_names: Set of tool names that should receive streaming events.
                                 If None, all tools receive streaming events.

        Returns:
            LlmResponse with delta tool call information, or None if no valid data
        """
        if not accumulated_tool_calls:
            return None

        parts = []
        for idx, tool_call_data in enumerate(accumulated_tool_calls):
            function_map: dict = tool_call_data.get(ToolKey.FUNCTION, {})
            name = function_map.get(ToolKey.NAME, "")
            tool_call_id = tool_call_data.get(ToolKey.ID, "")

            if not name:
                continue

            # Only process tools that are in the streaming_tool_names set
            if streaming_tool_names is not None and name not in streaming_tool_names:
                continue

            # Only process tool calls that have delta updates in this chunk
            if delta_arguments is None or idx not in delta_arguments:
                continue

            delta = delta_arguments[idx]
            # Delta mode: send only the delta for this chunk
            # Agent layer accumulates deltas to build complete JSON
            function_part = Part.from_function_call(name=name, args={const.TOOL_STREAMING_ARGS: delta})

            if tool_call_id:
                function_part.function_call.id = tool_call_id  # type: ignore

            parts.append(function_part)

        if not parts:
            return None

        streaming_content = Content(parts=parts, role=const.MODEL)
        return LlmResponse(
            content=streaming_content,
            partial=True,
        )

    def _verify_text_content_in_openai_message_response(
        self,
        response: dict,
        allow_content_none: bool = False,
    ) -> bool:
        """Verify if the text content exists in the openai message response.

        Args:
            response (`dict`):
                The JSON-format OpenAI response (After calling `model_dump`
                 function)
            allow_content_none (`bool`, defaults to `False`):
                If the content can be `None`

        Returns:
            `bool`: If the text content exists
        """
        choices: list[dict] = response.get(const.CHOICES, [{}])
        # Handle case where choices could be None (e.g., DeepSeek thinking events)
        if choices is None or not choices:
            return False
        if const.MESSAGE not in choices[0]:
            return False

        if not allow_content_none:
            return const.CONTENT in choices[0][const.MESSAGE]

        return True

    def _process_tool_calls_from_message(self, message: dict) -> Optional[List[ToolCall]]:
        """Process tool calls from a message.

        Args:
            message (`dict`): The message containing tool calls

        Returns:
            `Optional[List[ToolCall]]`: List of processed tool calls or None
        """
        tool_calls_data = message.get(const.TOOL_CALLS, [])
        if not tool_calls_data:
            return None

        tool_calls = []
        for tool_call in tool_calls_data:
            if tool_call is None:
                continue
            try:
                thought_sig = tool_call.get(ToolKey.THOUGHT_SIGNATURE)
                if not thought_sig and isinstance(tool_call.get(ToolKey.PROVIDER_SPECIFIC_FIELDS), dict):
                    thought_sig = tool_call[ToolKey.PROVIDER_SPECIFIC_FIELDS].get(ToolKey.THOUGHT_SIGNATURE)
                arguments = self._parse_tool_call_arguments(tool_call[ToolKey.FUNCTION][ToolKey.ARGUMENTS])
                tool_calls.append(
                    ToolCall(
                        id=tool_call[ToolKey.ID],
                        name=tool_call[ToolKey.FUNCTION][ToolKey.NAME],
                        arguments=arguments,
                        thought_signature=thought_sig,
                    ))
            except (KeyError, json.JSONDecodeError, TypeError) as ex:
                logger.warning("Failed to parse tool call: %s, error: %s", tool_call, ex)
                continue

        return tool_calls or None

    def _process_usage_from_response(self, response_dict: dict) -> Optional[GenerateContentResponseUsageMetadata]:
        """Extract usage metadata from a non-streaming response dict."""
        usage_data = response_dict.get(const.USAGE)
        return self._build_usage_metadata(usage_data) if usage_data is not None else None

    def _create_response_without_content(self, response_dict: dict) -> LlmResponse:
        """Create a LlmResponse without content."""
        # Parse usage if available
        usage = self._process_usage_from_response(response_dict)

        # Get finish reason
        choices: list[dict] = response_dict.get(const.CHOICES, [{}])
        finish_reason_raw = choices[0].get(const.FINISH_REASON) if choices else None
        error_code = None
        if finish_reason_raw and finish_reason_raw != FinishReason.STOP.value:
            error_code = finish_reason_raw

        # Get response ID
        response_id = response_dict.get("id")

        return LlmResponse(
            content=None,
            usage_metadata=usage,
            error_code=error_code,
            finish_reason=_to_genai_finish_reason(finish_reason_raw),
            finish_reason_raw=finish_reason_raw,
            response_id=response_id,
        )

    def _create_response_with_content(self, response_dict: dict) -> LlmResponse:
        """Create a LlmResponse with text content."""
        choices: list[dict] = response_dict.get(const.CHOICES, [{}])
        choice = choices[0] if choices else {}
        message: dict = choice.get(const.MESSAGE, {})

        # Extract content
        text_content = message.get(const.CONTENT, "")
        reasoning_content = message.get(const.REASONING_CONTENT)

        # Check for tool calls
        tool_calls = self._process_tool_calls_from_message(message)

        # If add_tools_to_prompt is enabled and we have text content, try to parse function calls from it
        if self.add_tools_to_prompt and text_content and not tool_calls:
            try:
                tool_prompt = self._create_tool_prompt()
                parsed_function_calls = self._adapter.parse_tool_prompt_function_calls(text_content, tool_prompt)
                if parsed_function_calls:
                    # Convert FunctionCall objects to ToolCall objects
                    tool_calls = []
                    for func_call in parsed_function_calls:
                        tool_call = ToolCall(
                            id=f"call_{uuid.uuid4().hex[:24]}",
                            name=func_call.name,  # type: ignore
                            arguments=func_call.args,
                        )  # type: ignore
                        tool_calls.append(tool_call)
            except Exception as ex:  # pylint: disable=broad-except
                logger.warning("Failed to parse function calls from text content: %s", ex)

        parts = []

        if reasoning_content:
            content_part = Part.from_text(text=reasoning_content)
            content_part.thought = True
            parts.append(content_part)

        # Add text content if present
        if text_content and not (tool_calls and self._adapter.should_suppress_tool_prompt_text()):
            content_part = Part.from_text(text=text_content)
            content_part.thought = False  # Regular text content is not thought
            parts.append(content_part)

        # Add function calls if present
        if tool_calls:
            for tool_call in tool_calls:
                # Create Part with function_call using the from_function_call method
                function_part = Part.from_function_call(name=tool_call.name, args=tool_call.arguments)
                # Set the id if available
                if tool_call.id:
                    function_part.function_call.id = tool_call.id  # type: ignore
                self._set_part_thought_signature(function_part, tool_call.thought_signature)
                parts.append(function_part)

        # Create content with parts
        if parts:
            content = Content(parts=parts, role=const.MODEL)
        else:
            # Fallback to empty text content if no parts
            empty_part = Part.from_text(text="")
            empty_part.thought = False  # Empty content is not thought
            content = Content(parts=[empty_part], role=const.MODEL)

        # Parse usage if available
        usage = self._process_usage_from_response(response_dict)

        # Get finish reason for error handling
        finish_reason_raw = choice.get(const.FINISH_REASON)
        error_code = None
        if finish_reason_raw and finish_reason_raw != FinishReason.STOP.value:
            error_code = finish_reason_raw

        # Get response ID
        response_id = response_dict.get("id")

        return LlmResponse(
            content=content,
            usage_metadata=usage,
            error_code=error_code,
            finish_reason=_to_genai_finish_reason(finish_reason_raw),
            finish_reason_raw=finish_reason_raw,
            response_id=response_id,
        )

    @staticmethod
    def _model_dump(value: Any) -> dict:
        """Return a dictionary for OpenAI SDK models and test doubles."""
        if isinstance(value, dict):
            return value
        return value.model_dump()

    def _convert_messages_to_responses_input(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Convert Chat Completions messages to Responses input items."""
        input_items: List[Dict[str, Any]] = []
        for message in messages:
            role = message.get(const.ROLE, const.USER)
            if role == const.TOOL:
                call_id = message.get(const.TOOL_CALL_ID)
                if not call_id:
                    logger.warning("Tool message missing tool_call_id; generating a "
                                   "unique id to avoid Responses API call_id collisions.")
                    call_id = f"unknown_{uuid.uuid4().hex[:8]}"
                input_items.append({
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": str(message.get(const.CONTENT, "")),
                })
                continue

            input_items.extend(message.get(_RESPONSES_INPUT_ITEMS) or [])

            content = message.get(const.CONTENT)
            if content not in (None, "", []):
                if isinstance(content, list):
                    converted_content = []
                    for item in content:
                        item_type = item.get("type")
                        if item_type == "image_url":
                            image = item.get("image_url") or {}
                            converted_content.append({
                                "type": "input_image",
                                "image_url": image.get("url", ""),
                                "detail": image.get("detail", "auto"),
                            })
                        elif item_type == "text":
                            converted_content.append({
                                "type": "output_text" if role == const.ASSISTANT else "input_text",
                                "text": item.get("text", ""),
                            })
                        else:
                            converted_content.append(item)
                    content = converted_content
                input_items.append({"role": role, "content": content})

            for tool_call in message.get(const.TOOL_CALLS, []) or []:
                function = tool_call.get(ToolKey.FUNCTION, {})
                input_items.append({
                    "type": "function_call",
                    "call_id": tool_call.get(ToolKey.ID) or f"call_{uuid.uuid4().hex[:24]}",
                    "name": function.get(ToolKey.NAME, ""),
                    "arguments": function.get(ToolKey.ARGUMENTS, "{}"),
                })
        return self._reorder_responses_function_call_outputs(input_items)

    @staticmethod
    def _reorder_responses_function_call_outputs(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ensure each function_call_output follows its function_call.

        The Responses API rejects a ``function_call_output`` whose matching
        ``function_call`` has not appeared earlier in the same input array.
        Message assembly can place tool responses before the assistant
        tool_calls message, so orphaned outputs are buffered and flushed right
        after their matching function_call (or at the end if the call never
        appears).  Items in canonical order are returned unchanged.
        """
        result: List[Dict[str, Any]] = []
        seen_calls: set[str] = set()
        buffered: Dict[str, Dict[str, Any]] = {}
        for item in items:
            item_type = item.get("type")
            call_id = item.get("call_id")
            if item_type == "function_call":
                result.append(item)
                if isinstance(call_id, str):
                    seen_calls.add(call_id)
                    output = buffered.pop(call_id, None)
                    if output is not None:
                        result.append(output)
            elif item_type == "function_call_output" and isinstance(call_id, str):
                if call_id in seen_calls:
                    result.append(item)
                else:
                    buffered.setdefault(call_id, item)
            else:
                result.append(item)
        result.extend(buffered.values())
        return result

    @staticmethod
    def _convert_tools_to_responses_format(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Flatten Chat Completions function definitions for Responses."""
        converted = []
        for tool in tools:
            if tool.get("type") != "function":
                converted.append(tool)
                continue
            function = dict(tool.get("function") or {})
            function["type"] = "function"
            converted.append(function)
        return converted

    @staticmethod
    def _convert_response_format_to_responses(response_format: Dict[str, Any]) -> Dict[str, Any]:
        """Convert Chat Completions response_format to Responses text config."""
        if response_format.get("type") == "json_schema":
            schema = dict(response_format.get("json_schema") or {})
            return {"format": {"type": "json_schema", **schema}}
        return {"format": dict(response_format)}

    def _convert_api_params_to_responses(self, api_params: Dict[str, Any]) -> Dict[str, Any]:
        """Translate shared generation parameters to ``responses.create``."""
        responses_params: Dict[str, Any] = {
            "model": api_params[ApiParamsKey.MODEL],
            "input": self._convert_messages_to_responses_input(api_params[ApiParamsKey.MESSAGES]),
            "stream": api_params[ApiParamsKey.STREAM],
        }
        parameter_map = {
            ApiParamsKey.TEMPERATURE: "temperature",
            ApiParamsKey.TOP_P: "top_p",
            ApiParamsKey.TOOL_CHOICE: "tool_choice",
            ApiParamsKey.PARALLEL_TOOL_CALLS: "parallel_tool_calls",
            ApiParamsKey.PROMPT_CACHE_KEY: "prompt_cache_key",
            ApiParamsKey.PROMPT_CACHE_RETENTION: "prompt_cache_retention",
        }
        for source, target in parameter_map.items():
            if source in api_params:
                responses_params[target] = api_params[source]

        # These shared generation parameters have no equivalent in the
        # Responses API. Forwarding them would make the OpenAI API reject the
        # request with an HTTP 400, so they are intentionally not mapped; warn
        # once per request so callers know the option was dropped.
        unsupported_responses_params = [
            key.value for key in (
                ApiParamsKey.STOP,
                ApiParamsKey.FREQUENCY_PENALTY,
                ApiParamsKey.PRESENCE_PENALTY,
                ApiParamsKey.SEED,
                ApiParamsKey.N,
            ) if key in api_params
        ]
        if unsupported_responses_params:
            logger.warning(
                "The Responses API does not support these parameters; they will be ignored: %s",
                ", ".join(unsupported_responses_params),
            )

        # The OpenAI Python SDK has used more than one Responses logprobs
        # shape. Keep this framework-level request private until we can inspect
        # the installed client's supported parameters immediately before send.
        response_logprobs = api_params.get(ApiParamsKey.LOGPROBS)
        top_logprobs = api_params.get(ApiParamsKey.TOP_LOGPROBS)
        if response_logprobs is not None or top_logprobs is not None:
            responses_params[_RESPONSES_LOGPROBS_REQUEST] = {
                "enabled": bool(response_logprobs) if response_logprobs is not None else bool(top_logprobs),
                "top_logprobs": top_logprobs,
            }

        max_output_tokens = api_params.get(ApiParamsKey.MAX_COMPLETION_TOKENS) or api_params.get(
            ApiParamsKey.MAX_TOKENS)
        if max_output_tokens:
            responses_params["max_output_tokens"] = max_output_tokens
        if ApiParamsKey.TOOLS in api_params:
            responses_params["tools"] = self._convert_tools_to_responses_format(api_params[ApiParamsKey.TOOLS])
        if ApiParamsKey.RESPONSE_FORMAT in api_params:
            responses_params["text"] = self._convert_response_format_to_responses(
                api_params[ApiParamsKey.RESPONSE_FORMAT])

        # Merge user-supplied responses_api_params.  Note: the "reasoning"
        # sub-dict is intentionally NOT deep-merged here because reasoning is
        # injected later in _generate_async_impl (via setdefault), which
        # already preserves user-supplied values.
        responses_params.update(self.responses_api_params)
        if responses_params.get("store") is False:
            include = responses_params.get("include")
            if include is None:
                include = []
            elif isinstance(include, str):
                include = [include]
            else:
                include = list(include)
            if "reasoning.encrypted_content" not in include:
                include.append("reasoning.encrypted_content")
            responses_params["include"] = include
        return responses_params

    @staticmethod
    def _prepare_responses_api_params(client: Any, api_params: Dict[str, Any]) -> Dict[str, Any]:
        """Adapt optional logprobs to the installed OpenAI client's capability.

        ``openai>=1.66`` exposes Responses but accepts neither of the later
        logprobs parameter shapes. Newer clients may expose either a top-level
        ``top_logprobs`` integer or a structured ``logprobs`` object.
        """
        prepared = dict(api_params)
        requested = prepared.pop(_RESPONSES_LOGPROBS_REQUEST, None)
        if not requested or not requested["enabled"]:
            return prepared

        supported = _responses_create_parameters(client)
        if "logprobs" in supported:
            prepared["logprobs"] = requested
            return prepared

        top_logprobs = requested["top_logprobs"]
        if "top_logprobs" in supported and top_logprobs:
            prepared["top_logprobs"] = top_logprobs
            return prepared

        raise ValueError("Responses logprobs requires an OpenAI SDK that supports the Responses "
                         "logprobs parameters; upgrade openai or disable logprobs.")

    @staticmethod
    def _responses_error(response_dict: dict) -> tuple[Optional[str], Optional[str]]:
        status = response_dict.get("status")
        if status not in {"failed", "incomplete", "cancelled"}:
            return None, None
        error = response_dict.get("error") or response_dict.get("incomplete_details") or {}
        if isinstance(error, dict):
            return str(error.get("code") or status), str(error.get("message") or error.get("reason") or status)
        return str(status), str(error)

    @staticmethod
    def _responses_finish_reason(response_dict: dict) -> tuple[Optional[str], Optional[GenaiFinishReason]]:
        """Derive the raw and normalized finish reason from a Responses payload."""
        status = response_dict.get("status")
        details = response_dict.get("incomplete_details") or {}
        reason = details.get("reason") if isinstance(details, dict) else None

        if status == "completed":
            return "completed", GenaiFinishReason.STOP
        if status == "incomplete":
            raw = str(reason) if reason else "incomplete"
            if reason == "max_output_tokens":
                return raw, GenaiFinishReason.MAX_TOKENS
            if reason == "content_filter":
                return raw, GenaiFinishReason.SAFETY
            return raw, GenaiFinishReason.OTHER
        if status in {"failed", "cancelled"}:
            return str(status), GenaiFinishReason.OTHER
        return None, None

    def _create_responses_response(self, response_dict: dict) -> LlmResponse:
        """Convert a completed Responses payload into ``LlmResponse``."""
        parts = []
        for item in response_dict.get("output") or []:
            item_type = item.get("type")
            if item_type == "reasoning":
                summaries = item.get("summary") or []
                if not summaries:
                    part = Part.from_text(text="")
                    part.thought = True
                    part.thought_signature = json.dumps(item, ensure_ascii=False).encode("utf-8")
                    parts.append(part)
                for index, summary in enumerate(summaries):
                    text = summary.get("text") if isinstance(summary, dict) else None
                    if text:
                        part = Part.from_text(text=text)
                        part.thought = True
                        if index == 0:
                            part.thought_signature = json.dumps(item, ensure_ascii=False).encode("utf-8")
                        parts.append(part)
            elif item_type == "message":
                for output_part in item.get("content") or []:
                    text = output_part.get("text") or output_part.get("refusal")
                    if text:
                        part = Part.from_text(text=text)
                        part.thought = False
                        parts.append(part)
            elif item_type == "function_call":
                arguments = json_loads_repair(item.get("arguments") or "{}")
                if not isinstance(arguments, dict):
                    logger.warning("Skipping Responses function call with non-dict arguments: %r", arguments)
                    continue
                part = Part.from_function_call(name=item.get("name", ""), args=arguments)
                part.function_call.id = item.get("call_id") or item.get("id")  # type: ignore
                parts.append(part)

        content = Content(parts=parts, role=const.MODEL) if parts else None
        usage = self._process_responses_usage(response_dict)
        error_code, error_message = self._responses_error(response_dict)
        finish_reason_raw, finish_reason = self._responses_finish_reason(response_dict)
        return LlmResponse(
            content=content,
            usage_metadata=usage,
            error_code=error_code,
            error_message=error_message,
            finish_reason=finish_reason,
            finish_reason_raw=finish_reason_raw,
            response_id=response_dict.get("id"),
        )

    async def _generate_responses_single(
        self,
        api_params: Dict[str, Any],
        http_options: Optional[Dict[str, Any]] = None,
    ) -> LlmResponse:
        """Generate one non-streaming response through the Responses API."""
        client = self._create_async_client()
        try:
            response = await client.responses.create(
                **self._prepare_responses_api_params(client, api_params),
                **(http_options or {}),
            )
            response_dict = self._model_dump(response)
            llm_response = self._create_responses_response(response_dict)
            return self._attach_provider_response_metadata(
                llm_response,
                self._extract_provider_response_metadata(response_dict),
            )
        finally:
            await self._http_client_provider.close_http_client(client)

    async def _generate_single(
        self,
        api_params: Dict[str, Any],
        request: LlmRequest,
        http_options: Dict[str, Any] | None = None,
        ctx: InvocationContext | None = None,
    ) -> LlmResponse:
        """Generate a single response (non-streaming)."""
        if http_options is None:
            http_options = {}
        client = self._create_async_client()
        try:
            response = await client.chat.completions.create(**api_params, **http_options)
            response_dict: dict = response.model_dump()

            # Check if the response contains valid text content or tool calls
            has_text_content = self._verify_text_content_in_openai_message_response(response_dict)
            has_tool_calls = False

            # Check for tool calls
            choices: list[dict] = response_dict.get(const.CHOICES, [{}])
            if choices and choices[0].get(const.MESSAGE, {}).get(const.TOOL_CALLS):
                has_tool_calls = True

            # Create response with content if we have text or tool calls
            if has_text_content or has_tool_calls:
                llm_response = self._create_response_with_content(response_dict)
            else:
                llm_response = self._create_response_without_content(response_dict)
            provider_response_metadata = self._extract_provider_response_metadata(response_dict)
            return self._attach_provider_response_metadata(llm_response, provider_response_metadata)
        finally:
            await self._http_client_provider.close_http_client(client)

    def _convert_tools_to_openai_format(self, tools: List[Tool]) -> List[Dict[str, Any]]:
        """Convert Google GenAI tools format to OpenAI tools format.

        Args:
            tools: List of Google GenAI Tool objects

        Returns:
            List of OpenAI-formatted tool dictionaries
        """
        openai_tools = []

        for tool in tools:
            # Handle Google GenAI Tool objects with function_declarations
            if tool.function_declarations:
                for func_decl in tool.function_declarations:
                    openai_tool = {
                        "type": "function",
                        "function": {
                            "name": func_decl.name or "",
                            "description": func_decl.description or "",
                        },
                    }

                    # Prefer raw JSON Schema when provided. OpenAPI and MCP
                    # tools use parameters_json_schema to preserve nested
                    # objects, required fields, and other JSON Schema details.
                    if func_decl.parameters_json_schema:
                        openai_tool["function"]["parameters"] = copy.deepcopy(func_decl.parameters_json_schema)
                    elif func_decl.parameters:
                        openai_tool["function"]["parameters"] = self._convert_schema_to_openai_format(
                            func_decl.parameters)
                    else:
                        # When parameters are empty, provide the proper OpenAI format structure
                        openai_tool["function"]["parameters"] = {"type": "object", "properties": {}}

                    openai_tools.append(openai_tool)

            # Handle already converted/direct OpenAI format
            elif isinstance(tool, dict) and tool.get("type") == "function":
                openai_tools.append(tool)

        return openai_tools

    def _clip_tool_response_text(self, text: str, tool_name: str) -> str:
        """Hard-clip tool response text to protect model context budget."""
        limit = self._tool_response_clip_chars
        if limit <= 0 or len(text) <= limit:
            return text
        truncated = len(text) - limit
        suffix = f"\n...[TRUNCATED {truncated} CHARS FROM TOOL RESPONSE: {tool_name}]"
        keep = max(0, limit - len(suffix))
        return text[:keep] + suffix

    def _convert_schema_to_openai_format(self, schema: Schema) -> Dict[str, Any]:
        """Convert Google GenAI Schema to OpenAI parameters format.

        Args:
            schema: Google GenAI Schema object

        Returns:
            OpenAI-formatted parameters dictionary
        """
        return genai_schema_to_json_schema(schema)

    def _ensure_additional_properties_false(self, schema: Dict[str, Any]) -> Dict[str, Any]:
        """Recursively ensure all object types in JSON Schema have additionalProperties: false.

        OpenAI API requires all object types to explicitly set additionalProperties: false.
        Note: Only GPT models need this parameter. Adding this parameter to other models may cause API calls to fail.

        Args:
            schema: JSON Schema dictionary

        Returns:
            Processed JSON Schema dictionary
        """
        # Only GPT models need additionalProperties: false, other models return the original schema
        if "gpt" not in self._model_name.lower():
            return schema

        if not isinstance(schema, dict):
            return schema

        result = schema.copy()

        # Check if it's an object type: type: object or has properties field
        if result.get("type") == "object" or "properties" in result:
            result["additionalProperties"] = False
            result.setdefault("type", "object")
            result.setdefault("properties", {})

        # Process all fields that may contain nested schemas
        for key, value in result.items():
            if isinstance(value, dict):
                result[key] = self._ensure_additional_properties_false(value)
            elif isinstance(value, list):
                result[key] = [
                    self._ensure_additional_properties_false(item) if isinstance(item, dict) else item for item in value
                ]

        return result

    def _build_response_format(self, config: GenerateContentConfig) -> Optional[Dict[str, Any]]:
        """Build OpenAI response format from Google GenAI config.

        Args:
            config: Google GenAI GenerateContentConfig object

        Returns:
            OpenAI response format dictionary or None
        """
        # Handle response_mime_type and response_schema
        if config.response_mime_type == "application/json":
            handled, response_format = self._adapter.build_response_format(config)
            if handled:
                return response_format

            if config.response_schema:
                # response_schema must be pydantic.BaseModel
                if not isinstance(config.response_schema, type(BaseModel)):
                    raise ValueError(f"{type(config.response_schema)} must be pydantic.BaseModel")
                openai_schema = config.response_schema.model_json_schema()  # type: ignore
                openai_schema = self._ensure_additional_properties_false(openai_schema)
                return {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "response_schema",
                        "schema": openai_schema,
                        "strict": True
                    },
                }
            elif config.response_json_schema:
                # Use provided JSON schema directly
                processed_schema = self._ensure_additional_properties_false(config.response_json_schema)
                return {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "response_schema",
                        "schema": processed_schema,
                        "strict": True
                    },
                }
            else:
                # Basic JSON mode
                return {"type": "json_object"}

        return None

    def _extract_http_options(self, config: GenerateContentConfig) -> Dict[str, Any]:
        """Extract HTTP options from config for OpenAI API calls.

        Args:
            config: Google GenAI GenerateContentConfig object

        Returns:
            Dictionary containing OpenAI-compatible HTTP options
        """
        http_opts = {}

        if not config.http_options:
            return http_opts

        http_options = config.http_options

        if http_options.headers:
            # Process headers, invoking callables if present
            processed_headers = {}
            for key, value in http_options.headers.items():
                if callable(value):
                    processed_headers[key] = value()
                else:
                    processed_headers[key] = value
            http_opts["extra_headers"] = processed_headers

        if http_options.timeout is not None:
            http_opts["timeout"] = http_options.timeout / 1000.0

        if http_options.extra_body:
            # Process extra_body, invoking callables if present
            processed_extra_body = {}
            for key, value in http_options.extra_body.items():
                if callable(value):
                    processed_extra_body[key] = value()
                else:
                    processed_extra_body[key] = value
            http_opts["extra_body"] = processed_extra_body

        return http_opts

    def _merge_configs(self, request_config: Optional[GenerateContentConfig]) -> GenerateContentConfig:
        """Merge the default generate_content_config with the request config.

        The request config takes precedence over the default config.
        If a field is set in the request config, it will override the default.
        If a field is not set in the request config, the default value will be used.

        Args:
            request_config: Config from the request (can be None)

        Returns:
            Merged GenerateContentConfig
        """
        # If no request config provided, use default config if available
        if not request_config:
            if self.generate_content_config:
                return self.generate_content_config.model_copy(deep=True)
            return GenerateContentConfig()

        # If no default config, return request config as is
        if not self.generate_content_config:
            return request_config

        # Get explicitly set fields from request_config using model_fields_set
        # This is more reliable than model_dump(exclude_unset=True) for enum handling
        request_set_fields = request_config.model_fields_set

        # Get explicitly set fields from default config
        default_set_fields = self.generate_content_config.model_fields_set

        # Set default values on request_config for fields that are not already set
        for field_name in default_set_fields:
            if field_name not in request_set_fields:
                # Only set if not already set in request_config
                default_value = getattr(self.generate_content_config, field_name)
                setattr(request_config, field_name, default_value)
                # Update model_fields_set to reflect that this field is now set
                request_config.model_fields_set.add(field_name)

        return request_config

    def _log_unsupported_config_options(self, config: GenerateContentConfig) -> None:
        """Log warnings for configuration options that are not supported in OpenAI.

        Args:
            config: Google GenAI GenerateContentConfig object
        """
        unsupported_options = []

        if config.top_k is not None:
            unsupported_options.append("top_k")
        if config.safety_settings:
            unsupported_options.append("safety_settings")
        if config.cached_content:
            unsupported_options.append("cached_content")
        if config.response_modalities:
            unsupported_options.append("response_modalities")
        if config.media_resolution:
            unsupported_options.append("media_resolution")
        if config.speech_config:
            unsupported_options.append("speech_config")
        if config.audio_timestamp:
            unsupported_options.append("audio_timestamp")
        if config.automatic_function_calling:
            unsupported_options.append("automatic_function_calling")

        if unsupported_options:
            logger.warning(
                "The following configuration options are not supported in OpenAI models and will be ignored: %s",
                ", ".join(unsupported_options),
            )

    @override
    async def _generate_async_impl(self,
                                   request: LlmRequest,
                                   stream: bool = False,
                                   ctx: InvocationContext | None = None) -> AsyncGenerator[LlmResponse, None]:
        """Generate content asynchronously."""
        self.validate_request(request)

        # Merge default config with request config
        merged_config = self._merge_configs(request.config)

        # Update request with merged config
        request.config = merged_config
        if (request.config and request.config.tools and self._adapter.requires_add_tools_to_prompt()
                and not self.add_tools_to_prompt):
            raise ValueError(f"{self._model_name} requires add_tools_to_prompt=True when tools are used.")

        # Prepare OpenAI API parameters
        messages = self._format_messages(request)

        # Debug log the formatted messages to help with troubleshooting
        logger.debug("Formatted messages for OpenAI API: %s", json.dumps(messages, indent=2))

        api_params: Dict[str, Any] = {
            ApiParamsKey.MODEL: self._model_name,
            ApiParamsKey.MESSAGES: messages,
            ApiParamsKey.STREAM: stream,
        }

        # Add configuration parameters
        try:
            if request.config:
                # Log warnings for unsupported configuration options
                self._log_unsupported_config_options(request.config)
                if request.config.max_output_tokens:
                    if self._adapter.use_max_tokens_only():
                        api_params[ApiParamsKey.MAX_TOKENS] = request.config.max_output_tokens
                    else:
                        # Use max_completion_tokens for newer models (preferred), fallback to max_tokens
                        api_params[ApiParamsKey.MAX_COMPLETION_TOKENS] = request.config.max_output_tokens
                        # Keep max_tokens for backward compatibility (skip for gpt models)
                        if "gpt-5" not in self._model_name.lower():
                            api_params[ApiParamsKey.MAX_TOKENS] = request.config.max_output_tokens
                if request.config.temperature is not None:
                    api_params[ApiParamsKey.TEMPERATURE] = request.config.temperature
                if request.config.top_p is not None:
                    api_params[ApiParamsKey.TOP_P] = request.config.top_p
                if request.config.stop_sequences:
                    api_params[ApiParamsKey.STOP] = request.config.stop_sequences

                # Additional OpenAI-specific parameters
                if request.config.frequency_penalty is not None and not self._adapter.should_skip_config_param(
                        "frequency_penalty"):
                    api_params[ApiParamsKey.FREQUENCY_PENALTY] = request.config.frequency_penalty
                if request.config.presence_penalty is not None and not self._adapter.should_skip_config_param(
                        "presence_penalty"):
                    api_params[ApiParamsKey.PRESENCE_PENALTY] = request.config.presence_penalty
                if request.config.seed is not None and not self._adapter.should_skip_config_param("seed"):
                    api_params[ApiParamsKey.SEED] = request.config.seed

                # Handle candidate count (maps to OpenAI's 'n' parameter)
                if (request.config.candidate_count is not None and request.config.candidate_count > 0
                        and not self._adapter.should_skip_config_param("candidate_count")):
                    api_params[ApiParamsKey.N] = request.config.candidate_count

                # Handle logprobs configuration
                if request.config.response_logprobs is not None:
                    api_params[ApiParamsKey.LOGPROBS] = request.config.response_logprobs
                if request.config.logprobs is not None and request.config.logprobs > 0:
                    api_params[ApiParamsKey.TOP_LOGPROBS] = request.config.logprobs

                # Currently, not support response_format for OpenAI
                # Handle response format for structured output
                response_format = self._build_response_format(request.config)
                if response_format:
                    api_params[ApiParamsKey.RESPONSE_FORMAT] = response_format

                # Handle tools - convert from Google GenAI format to OpenAI format
                if not self.add_tools_to_prompt and request.config.tools:
                    converted_tools = self._convert_tools_to_openai_format(request.config.tools)  # type: ignore
                    if converted_tools:
                        api_params[ApiParamsKey.TOOLS] = converted_tools
                        api_params[ApiParamsKey.TOOL_CHOICE] = "auto"
        except Exception as ex:  # pylint: disable=broad-except
            logger.error("Error in OpenAI API parameters: %s", ex, exc_info=True)
            raise ex

        cache_config = self._resolve_prompt_cache_config(ctx)
        if cache_config:
            if cache_config.prompt_cache_key:
                api_params[ApiParamsKey.PROMPT_CACHE_KEY] = cache_config.prompt_cache_key
            if cache_config.ttl:
                api_params[ApiParamsKey.PROMPT_CACHE_RETENTION] = cache_config.ttl

        # Extract HTTP options for API calls
        http_options = {}
        if request.config:
            http_options = self._extract_http_options(request.config)
        if self.use_responses_api:
            api_params = self._convert_api_params_to_responses(api_params)
            if (request.config and request.config.thinking_config and request.config.thinking_config.include_thoughts
                    and request.config.thinking_config.thinking_budget != 0):
                # Always request a readable reasoning summary so callers can
                # observe the model's reasoning. reasoning.effort is NOT
                # derived from thinking_budget here: supported effort values
                # vary by model (none/minimal/low/medium/high/xhigh/max) and
                # are passed through verbatim via ``responses_api_params``.
                reasoning = dict(api_params.get("reasoning") or {})
                reasoning.setdefault("summary", "auto")
                api_params["reasoning"] = reasoning
        else:
            # Chat Completions provider-specific thinking params.
            self._set_thinking(request, http_options)

        if stream:
            generator = (self._generate_responses_stream(api_params, request, http_options)
                         if self.use_responses_api else self._generate_stream(api_params, request, http_options, ctx))
            async for response in generator:
                yield response
        else:
            response = (await self._generate_responses_single(api_params, http_options) if self.use_responses_api else
                        await self._generate_single(api_params, request, http_options, ctx))
            yield response

    async def _generate_responses_stream(
        self,
        api_params: Dict[str, Any],
        request: LlmRequest,
        http_options: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[LlmResponse, None]:
        """Generate streaming responses through ``responses.create``."""
        client = self._create_async_client()
        response: Any = None
        response_id: Optional[str] = None
        completed_response: Optional[dict] = None
        accumulated_text = ""
        accumulated_reasoning = ""
        function_calls: Dict[str, Dict[str, Any]] = {}
        function_order: List[str] = []
        streaming_tool_names = getattr(request, "streaming_tool_names", None) or set()

        def upsert_function(item: dict) -> tuple[str, Dict[str, Any]]:
            item_id = str(item.get("id") or item.get("call_id") or f"fc_{len(function_order)}")
            if item_id not in function_calls:
                function_calls[item_id] = {
                    "type": "function_call",
                    "id": item.get("id"),
                    "call_id": item.get("call_id") or item.get("id"),
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments") or "",
                }
                function_order.append(item_id)
            else:
                current = function_calls[item_id]
                for key in ("id", "call_id", "name"):
                    if item.get(key):
                        current[key] = item[key]
                if item.get("arguments"):
                    current["arguments"] = item["arguments"]
            return item_id, function_calls[item_id]

        try:
            response = await client.responses.create(
                **self._prepare_responses_api_params(client, api_params),
                **(http_options or {}),
            )
            if response is None:
                raise ValueError("Empty response from Responses API")
            _patch_stream_response_to_drain_http_body(response)
            provider_response_metadata: dict[str, Any] = {}
            metadata_extraction_attempted = False
            async for event in response:
                event_dict = self._model_dump(event)
                if not metadata_extraction_attempted:
                    provider_response_metadata = self._extract_provider_response_metadata(event_dict)
                    metadata_extraction_attempted = True
                event_type = event_dict.get("type", "")
                logger.debug("OpenAI Responses event: %s", json.dumps(event_dict, ensure_ascii=False))

                response_data = event_dict.get("response") or {}
                if response_id is None and response_data.get("id"):
                    response_id = response_data["id"]
                if response_id is None and event_dict.get("response_id"):
                    response_id = event_dict["response_id"]

                if event_type == "error":
                    completed_response = {
                        "id": response_id,
                        "status": "failed",
                        "error": {
                            "code": event_dict.get("code") or "responses_stream_error",
                            "message": event_dict.get("message") or "Responses stream failed",
                        },
                        "output": [],
                    }
                    continue

                if event_type in {"response.output_text.delta", "response.refusal.delta"}:
                    delta = event_dict.get("delta") or ""
                    if delta:
                        accumulated_text += delta
                        part = Part.from_text(text=delta)
                        part.thought = False
                        yield LlmResponse(
                            content=Content(parts=[part], role=const.MODEL),
                            partial=True,
                            response_id=response_id,
                            custom_metadata={const.CHUNK: event_dict},
                        )
                    continue

                if event_type in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
                    delta = event_dict.get("delta") or ""
                    if delta:
                        accumulated_reasoning += delta
                        part = Part.from_text(text=delta)
                        part.thought = True
                        yield LlmResponse(
                            content=Content(parts=[part], role=const.MODEL),
                            partial=True,
                            response_id=response_id,
                            custom_metadata={const.CHUNK: event_dict},
                        )
                    continue

                if event_type in {"response.output_item.added", "response.output_item.done"}:
                    item = event_dict.get("item") or {}
                    if item.get("type") == "function_call":
                        upsert_function(item)
                    continue

                if event_type == "response.function_call_arguments.delta":
                    item_id = str(event_dict.get("item_id") or f"fc_{event_dict.get('output_index', 0)}")
                    function_call = function_calls.get(item_id)
                    if function_call is None:
                        continue
                    delta = event_dict.get("delta") or ""
                    function_call["arguments"] += delta
                    name = function_call.get("name", "")
                    if delta and name and name in streaming_tool_names:
                        part = Part.from_function_call(name=name, args={const.TOOL_STREAMING_ARGS: delta})
                        part.function_call.id = function_call.get("call_id")  # type: ignore
                        yield LlmResponse(
                            content=Content(parts=[part], role=const.MODEL),
                            partial=True,
                            response_id=response_id,
                            custom_metadata={
                                const.CHUNK: event_dict,
                                const.TOOL_STREAMING: True
                            },
                        )
                    continue

                if event_type == "response.function_call_arguments.done":
                    item_id = str(event_dict.get("item_id") or f"fc_{event_dict.get('output_index', 0)}")
                    item = event_dict.get("item") or {}
                    if item.get("type") == "function_call":
                        upsert_function(item)
                    elif item_id in function_calls:
                        function_calls[item_id]["arguments"] = event_dict.get("arguments") or ""
                    continue

                if event_type in {"response.completed", "response.failed", "response.incomplete"}:
                    completed_response = response_data

            if completed_response is None:
                output = []
                if accumulated_reasoning:
                    output.append({
                        "type": "reasoning",
                        "summary": [{
                            "type": "summary_text",
                            "text": accumulated_reasoning
                        }],
                    })
                if accumulated_text:
                    output.append({
                        "type": "message",
                        "role": "assistant",
                        "content": [{
                            "type": "output_text",
                            "text": accumulated_text
                        }],
                    })
                output.extend(function_calls[item_id] for item_id in function_order)
                completed_response = {"id": response_id, "status": "completed", "output": output}

            final_response = self._create_responses_response(completed_response)
            final_response.partial = False
            final_response.custom_metadata = {"stream_complete": True}

            yield self._attach_provider_response_metadata(final_response, provider_response_metadata)
        finally:
            await _aclose_openai_stream(response)
            try:
                await self._http_client_provider.close_http_client(client)
            except Exception:  # pylint: disable=broad-except
                logger.debug("Error closing HTTP client for Responses stream", exc_info=True)

    async def _generate_stream(
        self,
        api_params: Dict[str, Any],
        request: LlmRequest,
        http_options: Dict[str, Any] | None = None,
        ctx: InvocationContext | None = None,
    ) -> AsyncGenerator[LlmResponse, None]:
        """Generate streaming responses."""
        if http_options is None:
            http_options = {}
        thought_content = ""
        accumulated_content = ""
        visible_content = ""
        last_usage = None
        accumulated_tool_calls: list[dict] = []
        is_thinking = False  # Track whether we're currently in thinking mode
        response_id: str | None = None  # Track response ID from API
        final_finish_reason_raw: str | None = None  # Terminal chunk's finish_reason

        # For streaming tool call arguments - get the set of tool names that should stream
        streaming_tool_names = getattr(request, "streaming_tool_names", None) or set()

        # Create tool prompt instance for streaming if needed
        tool_prompt = None
        streaming_text_filter_state = None
        if self.add_tools_to_prompt:
            tool_prompt = self._create_tool_prompt()
            streaming_text_filter_state = {
                "content": self._adapter.create_streaming_text_filter_state(),
                "reasoning": self._adapter.create_streaming_text_filter_state(),
            }

        api_params[ApiParamsKey.STREAM_OPTS] = {ApiParamsKey.INCLUDE_USAGE: True}

        client = self._create_async_client()
        response: Any = None
        logger.debug("openai invoke with params: %s", api_params)
        try:
            response = await client.chat.completions.create(**api_params, **http_options)
            if response is None:
                raise ValueError("Empty response from API")
            _patch_stream_response_to_drain_http_body(response)

            provider_response_metadata: dict[str, Any] = {}
            metadata_extraction_attempted = False
            async for chunk in response:
                if chunk is None:
                    continue

                chunk_dict: dict = chunk.model_dump()
                logger.debug("🔥 RAW LLM CHUNK: %s", json.dumps(chunk_dict, ensure_ascii=False))
                if not metadata_extraction_attempted:
                    provider_response_metadata = self._extract_provider_response_metadata(chunk_dict)
                    metadata_extraction_attempted = True

                # Capture response ID from chunk (only set once from first chunk that has it)
                if response_id is None and chunk_dict.get("id"):
                    response_id = chunk_dict.get("id")

                # Check for thinking events first
                if self._is_thinking_event(chunk_dict):
                    thinking_state = self._get_thinking_state(chunk_dict)
                    if thinking_state == 0:
                        # Start thinking
                        is_thinking = True
                    elif thinking_state == 2:
                        # End thinking
                        is_thinking = False
                    # Handle thinking events - these are metadata about thinking state
                    # We can log them but don't need to yield them as content
                    continue

                # Verify if the chunk contains valid text content
                if not self._verify_text_content_in_delta_response(chunk_dict):
                    # Read the raw value directly so unknown provider reasons are
                    # not collapsed to FinishReason.ERROR by the parser below.
                    chunk_choices = chunk_dict.get(const.CHOICES) or []
                    if chunk_choices and isinstance(chunk_choices[0], dict):
                        chunk_finish_reason = chunk_choices[0].get(const.FINISH_REASON)
                        if chunk_finish_reason:
                            final_finish_reason_raw = chunk_finish_reason

                    # Process chunk without content (this is where tool calls are streamed)
                    _, usage, delta_arguments = self._process_chunk_without_content(chunk_dict, accumulated_tool_calls)

                    if usage:
                        last_usage = usage

                    # If streaming tool call arguments is enabled, yield partial tool call events
                    # delta_arguments being non-empty means tool calls were processed
                    if streaming_tool_names and delta_arguments and accumulated_tool_calls:
                        # Yield streaming tool call event with delta arguments
                        # Only for tools in streaming_tool_names
                        streaming_event = self._create_streaming_tool_call_response(accumulated_tool_calls,
                                                                                    delta_arguments,
                                                                                    streaming_tool_names)
                        if streaming_event:
                            yield streaming_event

                    continue

                # Process chunk with valid content
                choices = chunk_dict.get(const.CHOICES, [])
                if not choices:
                    continue  # Skip if no choices available
                choice: dict[str, dict] = choices[0]
                chunk_finish_reason = choice.get(const.FINISH_REASON)
                if chunk_finish_reason:
                    final_finish_reason_raw = chunk_finish_reason
                delta = choice[const.DELTA]

                # Handle reasoning content (thinking content) first
                if delta.get(const.REASONING_CONTENT):
                    reasoning_content = delta.get(const.REASONING_CONTENT)
                    if reasoning_content is not None:
                        partial_text = reasoning_content
                        if (tool_prompt and streaming_text_filter_state is not None
                                and self._adapter.should_filter_reasoning_text()):
                            reasoning_filter_state = streaming_text_filter_state["reasoning"]
                            partial_text = self._adapter.filter_streaming_text(reasoning_content,
                                                                               reasoning_filter_state)
                        if not partial_text:
                            continue

                        # Reasoning content is always thinking content
                        thought_content += partial_text

                        # Set thought flag to True for reasoning content
                        content_part = Part.from_text(text=partial_text)
                        content_part.thought = True

                        partial_content = Content(parts=[content_part], role=const.MODEL)
                        yield LlmResponse(
                            content=partial_content,
                            partial=True,
                            response_id=response_id,
                            custom_metadata={const.CHUNK: chunk_dict},
                        )

                # Handle regular content
                if delta.get(const.CONTENT):
                    content = delta.get(const.CONTENT)
                    if content is not None:
                        if not is_thinking:
                            accumulated_content += content
                        else:
                            thought_content += content

                        partial_text = content
                        if tool_prompt and streaming_text_filter_state is not None:
                            content_filter_state = streaming_text_filter_state["content"]
                            partial_text = self._adapter.filter_streaming_text(content, content_filter_state)
                        if not partial_text:
                            continue
                        if not is_thinking:
                            visible_content += partial_text

                        # Set thought flag based on current thinking state
                        content_part = Part.from_text(text=partial_text)
                        content_part.thought = is_thinking

                        partial_content = Content(parts=[content_part], role=const.MODEL)
                        yield LlmResponse(
                            content=partial_content,
                            partial=True,
                            response_id=response_id,
                            custom_metadata={const.CHUNK: chunk_dict},
                        )

                # Handle usage
                usage = self._process_usage(chunk_dict)
                if usage:
                    last_usage = usage

            if tool_prompt and streaming_text_filter_state is not None:
                if self._adapter.should_filter_reasoning_text():
                    flushed_reasoning_text = self._adapter.flush_streaming_text(
                        streaming_text_filter_state["reasoning"])
                    if flushed_reasoning_text:
                        thought_content += flushed_reasoning_text
                        content_part = Part.from_text(text=flushed_reasoning_text)
                        content_part.thought = True
                        partial_content = Content(parts=[content_part], role=const.MODEL)
                        yield LlmResponse(
                            content=partial_content,
                            partial=True,
                            response_id=response_id,
                            custom_metadata={"stream_filter_flushed": "reasoning"},
                        )

                flushed_content_text = self._adapter.flush_streaming_text(streaming_text_filter_state["content"])
                if flushed_content_text:
                    if not is_thinking:
                        visible_content += flushed_content_text
                    content_part = Part.from_text(text=flushed_content_text)
                    content_part.thought = is_thinking
                    partial_content = Content(parts=[content_part], role=const.MODEL)
                    yield LlmResponse(
                        content=partial_content,
                        partial=True,
                        response_id=response_id,
                        custom_metadata={"stream_filter_flushed": "content"},
                    )

            # Yield final complete response
            final_content = None

            parts = []

            if thought_content:
                logger.debug("Final accumulated thought content: %s...", thought_content[:200])
                content_part = Part.from_text(text=thought_content)
                content_part.thought = True
                parts.append(content_part)

            # Parse function calls from final accumulated content if add_tools_to_prompt is enabled
            complete_tool_calls = self._create_complete_tool_calls(accumulated_tool_calls)
            if tool_prompt and accumulated_content and not complete_tool_calls:
                try:
                    parsed_function_calls = self._adapter.parse_tool_prompt_function_calls(
                        accumulated_content, tool_prompt)
                    if parsed_function_calls:
                        # Convert FunctionCall objects to ToolCall objects
                        complete_tool_calls = []
                        for func_call in parsed_function_calls:
                            tool_call = ToolCall(id=f"call_{uuid.uuid4().hex[:24]}",
                                                 name=func_call.name,
                                                 arguments=func_call.args)
                            complete_tool_calls.append(tool_call)
                        logger.debug("Parsed %s function calls from final accumulated content",
                                     len(complete_tool_calls))
                except Exception as ex:  # pylint: disable=broad-except
                    logger.warning("Failed to parse function calls from final accumulated content: %s", ex)

            # Add text content if present
            final_text_content = accumulated_content
            if complete_tool_calls and self._adapter.should_suppress_tool_prompt_text():
                final_text_content = visible_content
            if final_text_content:
                logger.debug("Final accumulated regular content: %s...", final_text_content[:200])
                content_part = Part.from_text(text=final_text_content)
                content_part.thought = False  # Final accumulated content represents the answer, not thinking
                parts.append(content_part)

            if complete_tool_calls:
                for tool_call in complete_tool_calls:
                    # Create Part with function_call using the from_function_call method
                    function_part = Part.from_function_call(name=tool_call.name, args=tool_call.arguments)
                    # Set the id if available
                    if tool_call.id:
                        function_part.function_call.id = tool_call.id  # type: ignore
                    self._set_part_thought_signature(function_part, tool_call.thought_signature)
                    parts.append(function_part)

            # Create final content with parts
            if parts:
                final_content = Content(parts=parts, role=const.MODEL)

            # Convert usage to the expected format for LlmResponse
            final_usage = None
            if last_usage:
                # Create a compatible usage metadata object
                final_usage = last_usage  # Use the existing usage object for now
            final_response = LlmResponse(
                content=final_content,
                usage_metadata=final_usage,
                partial=False,
                finish_reason=_to_genai_finish_reason(final_finish_reason_raw),
                finish_reason_raw=final_finish_reason_raw,
                response_id=response_id,
                custom_metadata={"stream_complete": True},
            )
            yield self._attach_provider_response_metadata(final_response, provider_response_metadata)
        finally:
            await _aclose_openai_stream(response)
            await self._http_client_provider.close_http_client(client)
