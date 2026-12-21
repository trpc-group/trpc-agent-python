# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSH-backed tRPC agent."""

from __future__ import annotations

import base64
import inspect
import json
import re
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

from deepseek_harness import JsonObject
from pydantic import Field
from pydantic import PrivateAttr

from trpc_agent_sdk.agents import BaseAgent
from trpc_agent_sdk.agents import CallbackFilter
from trpc_agent_sdk.agents import ModelCallback
from trpc_agent_sdk.agents import ToolCallback
from trpc_agent_sdk.cancel import mark_steering_content
from trpc_agent_sdk.context import InvocationContext
from trpc_agent_sdk.events import Event
from trpc_agent_sdk.exceptions import RunCancelledException
from trpc_agent_sdk.log import logger
from trpc_agent_sdk.models import LlmRequest
from trpc_agent_sdk.sessions import session_key
from trpc_agent_sdk.telemetry import CustomMetricsReporter
from trpc_agent_sdk.telemetry import CustomTraceReporter
from trpc_agent_sdk.tools import BaseTool
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import FileData
from trpc_agent_sdk.types import FunctionCall
from trpc_agent_sdk.types import FunctionResponse
from trpc_agent_sdk.types import Part

from ._config import DSHConfig
from ._config import DSHRunModel
from ._protocol import DSHRunInput
from ._protocol import DeltaFrame
from ._protocol import EventFrame
from ._protocol import Frame
from ._protocol import StatusFrame
from ._protocol import TRPC_DSH_SESSION_KEY
from ._runtime import DSHRuntime

_IMAGE_MIME_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
})


class DSHAgent(BaseAgent):
    """Run tRPC invocations through a DeepSeek Harness runtime.

    One ``DSHAgent`` owns one DSH subprocess. Call :meth:`init` once before the
    first run and :meth:`destroy` when the process is no longer needed. Model
    routes and the default selection live in
    :class:`~trpc_agent_sdk.plugins.dsh.DSHConfig`; when
    ``DSHConfig.model`` is ``None``, the DSH profile owns model configuration.

    Model and tool callbacks reuse the framework callback types
    (:data:`~trpc_agent_sdk.agents.ModelCallback` and
    :data:`~trpc_agent_sdk.agents.ToolCallback`) and are triggered from
    converted tRPC events. ``before_model_callback`` runs once when this run
    produces its first converted event and receives an empty request; the other
    callbacks are triggered from converted events. Each callback receives the
    converted Python-side framework objects for observation, runs sequentially,
    and has its return value ignored; callbacks are intended to be read-only.
    Modifying those objects does not affect the DSH run (model requests and tool
    execution are unchanged) and only changes the converted event visible to
    Python callers; developers should weigh the trade-offs before modifying
    them.
    Ordinary callback exceptions are logged and do not interrupt the DSH run;
    ``asyncio.CancelledError`` and ``KeyboardInterrupt`` propagate normally.
    Events from other DSH sessions (for example a subagent session) are not
    delivered to this invocation.
    """

    dsh_conf: DSHConfig = Field(repr=False, exclude=True)
    """DSH launch, workspace, and model configuration.

    Model selection lives in ``dsh_conf.model``. ``DSHAgent`` never calls the
    model directly; it only forwards the selection to DSH.

    Example:
        >>> DSHAgent(
        ...     name="dsh_agent",
        ...     dsh_conf=DSHConfig(
        ...         dsh_home="/data/dsh-home",
        ...         profile="custom",
        ...         model=DSHModelProvider(
        ...             provider="team-gateway",
        ...             api=DSHProviderAPI.OPENAI_COMPLETIONS,
        ...             base_url="https://gateway.example/v1",
        ...             models=[DSHModel(id="deepseek-chat")],
        ...         ),
        ...     ),
        ... )
    """

    custom_persistent: bool = Field(default=False, exclude=True)
    """Whether the user profile's persistence plugin owns the DSH session JSONL.

    ``False`` (default): the framework reads/writes
    ``Session.state[TRPC_DSH_SESSION_KEY]`` and sends ``jsonl`` with each
    prompt. ``True``: the framework leaves session state alone, omits
    ``jsonl`` from the prompt and never calls ``session/trpc-jsonl``; the
    user's DSH ``SessionPersistence`` plugin must persist/restore it.
    """

    custom_dsh_input: Callable[
        [InvocationContext, DSHRunInput],
        Awaitable[None],
    ] | None = Field(default=None, exclude=True)
    """Optional async callback invoked once per turn.

    It runs after the framework has built the default :class:`DSHRunInput`
    (including text / image / file blocks) and before ``session/trpc-prompt``
    is sent. Mutate ``run_input`` in place; the framework always sends the
    object it built, so returning a new ``DSHRunInput`` is not supported.
    Typical uses are setting a per-user ``cwd``, selecting per-turn
    ``model``, supplying a per-user ``api_key``, adding a durable attachment
    block, or replacing ``run_input.jsonl``.

    When ``DSHConfig.model`` is configured, ``run_input.model`` is initialized
    with the configured default ``provider`` / ``model`` but without a
    ``reasoning_effort``; adjust its ``provider`` / ``model`` /
    ``reasoning_effort`` / ``api_key`` fields or assign a replacement. After
    the callback, when ``reasoning_effort`` is still ``None``, it is resolved
    from the selected model's catalog entry. When ``DSHConfig.model`` is
    ``None``, ``run_input.model`` starts as ``None`` and is forwarded without
    catalog validation if set; ``None`` means using the runtime default model,
    and per-turn ``api_key`` overrides are unavailable in that mode because the
    server has no provider protocol metadata.

    ``Part.file_data`` URIs that are not base64 data URIs are skipped with a
    warning; the callback can inspect ``ctx.user_content`` and append a
    replacement block to ``run_input.content_blocks``.

    Example:
        >>> async def custom_dsh_input(
        ...     ctx: InvocationContext,
        ...     run_input: DSHRunInput,
        ... ) -> None:
        ...     run_input.cwd = f"/workspace/{ctx.user_id}"
    """

    before_model_callback: ModelCallback | None = Field(default=None, exclude=True)
    """Optional :data:`~trpc_agent_sdk.agents.ModelCallback` run on the first converted event.

    It is invoked once per run when this run converts its first DSH event, not
    when the model request is sent, with ``(ctx, LlmRequest())``. The request is
    intentionally empty because DSH does not expose the model request to
    Python; changes to it do not affect the DSH run. A single callback or a list
    is accepted; sync and async callbacks are both supported. Return values are
    ignored.
    """

    after_model_callback: ModelCallback | None = Field(default=None, exclude=True)
    """Optional :data:`~trpc_agent_sdk.agents.ModelCallback` run on ``assistant/message``.

    It is invoked with ``(ctx, llm_response)`` using the converted Event (which
    inherits from :class:`~trpc_agent_sdk.models.LlmResponse`), so the callback
    can read content, usage metadata, and ``interrupted``. It runs once per
    complete assistant message, not for streaming deltas. The event is the
    converted Python-side Event; changes to it do not affect the DSH run and
    only affect what Python callers observe. Callbacks should treat it as
    read-only. Return values are ignored.
    """

    before_tool_callback: ToolCallback | None = Field(default=None, exclude=True)
    """Optional :data:`~trpc_agent_sdk.agents.ToolCallback` run on assistant tool calls.

    It is invoked with ``(ctx, tool, args, None)`` for each function call part
    in a converted assistant event. ``tool`` is a
    :class:`~trpc_agent_sdk.tools.BaseTool` proxy exposing ``name`` and
    ``call_id``; ``args`` is the parsed arguments dict from the event. It is
    not a pre-execution hook: DSH does not wait for callbacks before running
    the tool. Changes to ``args`` do not affect the DSH tool call and are not
    recommended; callbacks should treat the arguments as read-only. Return
    values are ignored.
    """

    after_tool_callback: ToolCallback | None = Field(default=None, exclude=True)
    """Optional :data:`~trpc_agent_sdk.agents.ToolCallback` run on tool results.

    It is invoked with ``(ctx, tool, args, response)`` for each function
    response part in a converted tool result event. ``args`` comes from the
    matching assistant function call when available, otherwise ``{}``;
    ``response`` is the :class:`~trpc_agent_sdk.types.FunctionResponse`
    response dict from the current tool-result event. Changes to these
    Python-side objects do not affect the DSH run; in particular, ``args``
    belongs to the earlier assistant event that may already have been traced
    or stored, so changes to it are not guaranteed to be observed later.
    Callbacks should treat the arguments as read-only. Return values are
    ignored.
    """

    _runtime: DSHRuntime | None = PrivateAttr(default=None)

    async def init(self) -> None:
        """Start the DSH runtime and complete the initialize handshake.

        This is an application-lifecycle call, not a per-turn call: call it once
        at startup and ``destroy()`` once before exit. Calling it more than once
        in sequence is a no-op; concurrent calls are not supported.
        """

        if self._runtime is None:
            self._runtime = DSHRuntime(
                self.dsh_conf,
                custom_persistent=self.custom_persistent,
            )
        try:
            await self._runtime.init()
        except BaseException:
            self._runtime = None
            raise

    async def destroy(self) -> None:
        """Shut down the DSH runtime and release its subprocess."""

        if self._runtime is None:
            return
        try:
            await self._runtime.destroy()
        finally:
            self._runtime = None

    async def _run_async_impl(
        self,
        ctx: InvocationContext,
    ) -> AsyncGenerator[Event, None]:
        runtime = self._runtime
        if runtime is None:
            raise RuntimeError("DSHAgent is not initialized; call init() first")

        await ctx.raise_if_cancelled()
        run_input = await self._prepare_run(ctx)
        converter = _EventConverter(
            invocation_id=ctx.invocation_id,
            author=self.name,
            branch=ctx.branch,
        )
        callback_invoker = _CallbackInvoker(
            ctx,
            before_model_callback=self.before_model_callback,
            after_model_callback=self.after_model_callback,
            before_tool_callback=self.before_tool_callback,
            after_tool_callback=self.after_tool_callback,
        )
        cancel_event = await ctx.get_cancel_event()
        trace_reporter = CustomTraceReporter(
            agent_name=self.name,
            model_prefix="dsh",
            tool_description_prefix="DSH tool",
        )
        metrics_reporter = CustomMetricsReporter(agent_name=self.name, model_prefix="dsh")

        cancelled = False
        cancel_sent = False
        try:
            async for frame in runtime.run(run_input):
                event = converter.convert(frame)
                if event is not None:
                    await callback_invoker.on_event(event)
                    trace_reporter.trace_event(ctx, event)
                    metrics_reporter.report_event(ctx, event)
                    yield event
                # Cancellation checkpoint: one frame at a time, like the
                # built-in agents. The first frame that arrives after the
                # cancel signal carries the request to DSH; the turn then
                # settles on its own and the loop ends at session.status idle.
                # DSH may already have settled the turn while Python is still
                # draining queued frames, so only an accepted request flips
                # ``cancelled``; a settled run completes normally.
                if not cancel_sent and cancel_event is not None and cancel_event.is_set():
                    cancel_sent = True
                    accepted = await runtime.cancel(run_input.session_id)
                    if accepted is True:
                        cancelled = True
                if cancel_sent:
                    # Cancel wins: steering queued for this run is dropped.
                    continue
                if isinstance(frame, StatusFrame) and frame.status == "idle":
                    # The turn has ended; DSH has no run left to steer.
                    continue
                # Steering checkpoint, same cadence: the first frame that
                # arrives after a steering message carries it to DSH, which
                # claims it at the start of the next step.
                steering = await ctx.consume_steering()
                if steering is not None:
                    steering_event = await self._steer(ctx, runtime, run_input.session_id, steering)
                    if steering_event is not None:
                        yield steering_event
        except Exception:
            # Turn errors and cancellation both persist the snapshot before
            # the exception escapes. A cancelled turn is fully recorded on the
            # DSH side, so the next turn resumes from the aborted turn.
            state_event = await self._final_state_event(ctx, runtime, run_input.session_id)
            if state_event is not None:
                yield state_event
            raise

        state_event = await self._final_state_event(ctx, runtime, run_input.session_id)
        if state_event is not None:
            yield state_event
        if cancelled:
            raise RunCancelledException(f"DSH run for session {run_input.session_id} was cancelled")

    async def _steer(
        self,
        ctx: InvocationContext,
        runtime: DSHRuntime,
        session_id: str,
        content: Content,
    ) -> Event | None:
        """Send one steering message to DSH and return its hidden tRPC event.

        DSH receives the content with the framework's steering markers, so the
        model can tell it was appended while the turn was running. Returns
        ``None`` when DSH did not accept the message, so the tRPC session does
        not record steering the model never saw.
        """

        try:
            content_blocks = self._default_content_blocks(content)
            if not content_blocks:
                logger.warning("Dropping DSH steering for session %s: no convertible parts", session_id)
                return None
            marked = mark_steering_content(content)
            marker_blocks = self._default_content_blocks(mark_steering_content(Content(role="user")))
            blocks = [marker_blocks[0], *content_blocks, marker_blocks[1]]
            if not await runtime.steer(session_id, blocks):
                logger.warning("DSH steering for session %s was not delivered", session_id)
                return None
        except Exception as ex:
            logger.warning(
                "Dropping DSH steering for session %s: %s",
                session_id,
                ex,
                exc_info=True,
            )
            return None
        return Event(
            invocation_id=ctx.invocation_id,
            author="user",
            branch=ctx.branch,
            content=marked,
            visible=False,
        )

    async def _final_state_event(
        self,
        ctx: InvocationContext,
        runtime: DSHRuntime,
        session_id: str,
    ) -> Event | None:
        if self.custom_persistent:
            return None
        try:
            jsonl = await runtime.get_jsonl(session_id)
        except Exception as ex:
            logger.warning(
                "Failed to fetch DSH session JSONL for session %s: %s",
                session_id,
                ex,
                exc_info=True,
            )
            return None
        state_event = Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            branch=ctx.branch,
            visible=False,
            partial=False,
        )
        state_event.actions.state_delta[TRPC_DSH_SESSION_KEY] = jsonl
        return state_event

    async def _prepare_run(self, ctx: InvocationContext) -> DSHRunInput:
        if self.custom_persistent:
            jsonl = None
        else:
            raw = ctx.session.state.get(TRPC_DSH_SESSION_KEY)
            jsonl = raw if isinstance(raw, str) else ""

        default_model = self.dsh_conf.default_model()
        if default_model is not None:
            # Leave reasoning_effort unset until after the callback so a
            # provider/model switch does not inherit the default model's effort.
            default_model = DSHRunModel(provider=default_model.provider, model=default_model.model)
        custom_data = dict(ctx.run_config.custom_data) if ctx.run_config else {}
        run_input = DSHRunInput(
            session_id=session_key(ctx.app_name, ctx.user_id, ctx.session.id),
            content_blocks=self._default_content_blocks(ctx.user_content),
            # _run_async_impl has already validated _runtime.
            cwd=str(self._runtime.runtime_cwd),
            jsonl=jsonl,
            meta=custom_data,
            model=default_model,
        )
        if self.custom_dsh_input is not None:
            built = await self.custom_dsh_input(ctx, run_input)
            if built is not None and built is not run_input:
                raise TypeError("custom_dsh_input must modify run_input in place")
        if self.custom_persistent and run_input.jsonl is not None:
            raise ValueError("custom_dsh_input must not set jsonl when custom_persistent=True")
        self._validate_run_input(run_input)
        if run_input.model is not None:
            self._resolve_reasoning_effort(run_input.model)
        return run_input

    def _default_content_blocks(self, content: Content | None) -> list[JsonObject]:
        """Convert text, inline bytes, and base64 data URIs into DSH content blocks.

        Image/file bytes are sent as encoded blocks; the JS plugin admits them
        into durable attachment references before creating the user message.
        ``Part.file_data`` is only converted for the
        ``data:<mime>;base64,<payload>`` form. Other URIs, malformed data URIs,
        invalid base64, MIME conflicts, and empty payloads are skipped with a
        warning; ``custom_dsh_input`` can append a replacement block.
        """

        blocks: list[JsonObject] = []
        if content is None or not content.parts:
            return blocks

        for index, part in enumerate(content.parts):
            text = getattr(part, "text", None)
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
                continue

            inline = getattr(part, "inline_data", None)
            if inline is not None:
                data = getattr(inline, "data", None)
                if not isinstance(data, (bytes, bytearray)):
                    raise ValueError("DSH inline_data requires bytes")
                if not data:
                    raise ValueError("DSH inline_data must not be empty")

                mime_type = getattr(inline, "mime_type", None)
                mime = mime_type.strip().lower() if isinstance(mime_type, str) else ""
                blocks.append(self._encoded_block(bytes(data), mime, self._part_name(part)))
                continue

            file_data = getattr(part, "file_data", None)
            if file_data is not None:
                block = self._data_uri_block(index, part, file_data)
                if block is not None:
                    blocks.append(block)

        return blocks

    def _encoded_block(
        self,
        data: bytes,
        mime_type: str,
        name: str | None,
    ) -> JsonObject:
        """Build one encoded image/file block from raw bytes."""

        encoded = base64.b64encode(data).decode("ascii")
        if mime_type in _IMAGE_MIME_TYPES:
            block: JsonObject = {
                "type": "image",
                "data": encoded,
                "mimeType": mime_type,
            }
        else:
            block = {"type": "file", "data": encoded}
        if name is not None:
            block["name"] = name
        return block

    def _part_name(self, part: Part) -> str | None:
        metadata = getattr(part, "part_metadata", None)
        name = metadata.get("name") if isinstance(metadata, dict) else None
        return name if isinstance(name, str) and name else None

    def _data_uri_block(
        self,
        index: int,
        part: Part,
        file_data: FileData,
    ) -> JsonObject | None:
        """Convert a base64 data URI, or warn and drop it."""

        uri = getattr(file_data, "file_uri", None)
        display_name = getattr(file_data, "display_name", None)
        name = display_name if isinstance(display_name, str) and display_name else self._part_name(part)
        label = name or "<unnamed>"

        if not isinstance(uri, str) or not uri.startswith("data:"):
            scheme = uri.split(":", 1)[0] if isinstance(uri, str) and ":" in uri else "unknown"
            logger.warning(
                "Dropping DSH file_data part %d (%s): unsupported URI scheme %r; "
                "only data:<mime>;base64,<payload> is supported",
                index,
                label,
                scheme,
            )
            return None

        header, sep, payload = uri[5:].partition(",")
        segments = header.split(";")
        if not sep or len(segments) != 2 or segments[1] != "base64":
            logger.warning(
                "Dropping DSH file_data part %d (%s): expected data:<mime>;base64,<payload>",
                index,
                label,
            )
            return None

        mime = segments[0].strip().lower()
        if not mime:
            logger.warning(
                "Dropping DSH file_data part %d (%s): missing MIME type",
                index,
                label,
            )
            return None

        declared = getattr(file_data, "mime_type", None)
        declared_mime = declared.strip().lower() if isinstance(declared, str) else ""
        if declared_mime and declared_mime != mime:
            logger.warning(
                "Dropping DSH file_data part %d (%s): mime_type %r conflicts with data URI MIME %r",
                index,
                label,
                declared_mime,
                mime,
            )
            return None

        # RFC 2397 allows the data to be percent-encoded, and producers such as
        # ``base64.encodebytes`` wrap the payload at 76 characters. Normalize
        # both before validating.
        normalized = re.sub(r"\s+", "", unquote(payload))
        try:
            data = base64.b64decode(normalized, validate=True)
        except ValueError:
            logger.warning(
                "Dropping DSH file_data part %d (%s): payload is not valid base64",
                index,
                label,
            )
            return None

        if not data:
            logger.warning(
                "Dropping DSH file_data part %d (%s): empty payload",
                index,
                label,
            )
            return None

        return self._encoded_block(data, mime, name)

    def _validate_content_blocks(self, blocks: list[JsonObject]) -> None:
        if not isinstance(blocks, list):
            raise TypeError("DSHRunInput.content_blocks must be a list")
        if not blocks:
            raise ValueError("DSHRunInput.content_blocks must not be empty")

        for block in blocks:
            if not isinstance(block, dict):
                raise TypeError("DSHRunInput.content_blocks must contain JSON objects")
            block_type = block.get("type")
            if not isinstance(block_type, str) or not block_type:
                raise ValueError("DSH content block requires a non-empty string type")

            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str) or not text:
                    raise ValueError("DSH text block requires a non-empty text field")
                continue

            if block_type not in ("image", "file"):
                # DSH content blocks are merge-extensible; let the runtime validate
                # plugin-defined types.
                continue

            has_attachment = isinstance(block.get("attachment"), dict)
            data = block.get("data")
            has_data = isinstance(data, str) and bool(data)
            if has_attachment == has_data:
                raise ValueError(f"DSH {block_type} block requires exactly one of attachment or data")
            if block_type == "image" and has_data:
                mime_type = block.get("mimeType")
                if not isinstance(mime_type, str) or not mime_type:
                    raise ValueError("encoded DSH image block requires mimeType")

    def _validate_run_input(self, run_input: DSHRunInput) -> None:
        """Validate the final input after ``custom_dsh_input`` has run."""

        if not isinstance(run_input.session_id, str):
            raise TypeError("DSHRunInput.session_id must be a string")
        if not run_input.session_id.strip():
            raise ValueError("DSHRunInput.session_id must not be empty")

        self._validate_content_blocks(run_input.content_blocks)

        if run_input.jsonl is not None and not isinstance(run_input.jsonl, str):
            raise TypeError("DSHRunInput.jsonl must be a string")

        if run_input.cwd is not None:
            if not isinstance(run_input.cwd, str):
                raise TypeError("DSHRunInput.cwd must be a string")
            if not run_input.cwd.strip():
                raise ValueError("DSHRunInput.cwd must not be empty")

        if not isinstance(run_input.meta, dict):
            raise TypeError("DSHRunInput.meta must be a JSON object")

        if run_input.model is not None:
            if not isinstance(run_input.model, DSHRunModel):
                raise TypeError("DSHRunInput.model must be a DSHRunModel")
            self._validate_model_selection(run_input.model)

    def _resolve_reasoning_effort(self, model: DSHRunModel) -> None:
        """Fill the selected model's catalog reasoning_effort when unset."""

        if model.reasoning_effort is not None:
            return
        for provider in self.dsh_conf.model_provider_list():
            if provider.provider != model.provider:
                continue
            for entry in provider.models:
                if entry.id == model.model:
                    if entry.reasoning_effort is not None:
                        model.reasoning_effort = entry.reasoning_effort
                    return

    def _validate_model_selection(self, model: DSHRunModel) -> None:
        """Validate the selected provider and model id against the configured routes."""

        if not model.provider.strip():
            raise ValueError("DSHRunModel.provider must not be empty")
        if not model.model.strip():
            raise ValueError("DSHRunModel.model must not be empty")

        providers = self.dsh_conf.model_provider_list()
        if not providers:
            return
        provider = next((item for item in providers if item.provider == model.provider), None)
        if provider is None:
            raise ValueError(f"unknown DSH provider {model.provider!r}")
        if not any(item.id == model.model for item in provider.models):
            raise ValueError(f"DSH model {model.model!r} is not configured for provider {model.provider!r}")


class _DSHTool(BaseTool):
    """BaseTool proxy for a tool executed inside DSH."""

    def __init__(self, name: str, call_id: str) -> None:
        super().__init__(name=name, description="")
        self.call_id = call_id

    async def _run_async_impl(self, *, tool_context: InvocationContext, args: dict[str, Any]) -> Any:
        raise RuntimeError("DSH tools execute inside the DeepSeek Harness runtime; "
                           "the callback tool proxy cannot run them")


class _CallbackInvoker:
    """Dispatch model and tool callbacks for one invocation."""

    def __init__(
        self,
        ctx: InvocationContext,
        *,
        before_model_callback: ModelCallback | None = None,
        after_model_callback: ModelCallback | None = None,
        before_tool_callback: ToolCallback | None = None,
        after_tool_callback: ToolCallback | None = None,
    ) -> None:
        self._ctx = ctx
        self._before_model_callback = before_model_callback
        self._after_model_callback = after_model_callback
        self._before_tool_callback = before_tool_callback
        self._after_tool_callback = after_tool_callback
        self._before_model_called = False
        self._pending_tool_args: dict[str, dict[str, Any]] = {}

    async def on_event(self, event: Event) -> None:
        """Trigger callbacks for one converted event."""

        if not self._before_model_called:
            self._before_model_called = True
            await self._invoke(
                self._before_model_callback,
                "before_model",
                (self._ctx, LlmRequest()),
            )
        if event.partial:
            return
        responses = event.get_function_responses()
        if responses:
            await self._handle_tool_responses(responses)
            return
        await self._handle_assistant_event(event)

    async def _handle_tool_responses(self, responses: list[FunctionResponse]) -> None:
        for response in responses:
            call_id = response.id or ""
            args = self._pending_tool_args.pop(call_id, {})
            await self._invoke(
                self._after_tool_callback,
                "after_tool",
                (
                    self._ctx,
                    _DSHTool(response.name or "tool", call_id),
                    args,
                    response.response or {},
                ),
            )

    async def _handle_assistant_event(self, event: Event) -> None:
        await self._invoke(
            self._after_model_callback,
            "after_model",
            (self._ctx, event),
        )
        for call in event.get_function_calls():
            call_id = call.id or ""
            args = call.args or {}
            if call_id:
                self._pending_tool_args[call_id] = args
            await self._invoke(
                self._before_tool_callback,
                "before_tool",
                (
                    self._ctx,
                    _DSHTool(call.name or "tool", call_id),
                    args,
                    None,
                ),
            )

    async def _invoke(
        self,
        callbacks: ModelCallback | ToolCallback | None,
        label: str,
        callback_args: tuple[Any, ...],
    ) -> None:
        for callback in CallbackFilter.canonical_callbacks(callbacks):
            try:
                result = callback(*callback_args)
                if inspect.isawaitable(result):
                    await result
            except Exception as ex:  # pylint: disable=broad-except
                logger.warning("DSH %s callback failed: %s", label, ex, exc_info=True)


class _EventConverter:
    """Convert DSH frames into tRPC events for one invocation.

    ``assistant/message`` is the model's complete response: its text,
    reasoning, and tool-call blocks all become parts of one event, together
    with the token usage, matching the terminal event of ``LlmAgent``.
    ``tool/call`` is an execution-side frame and is not surfaced.
    ``tool/result`` becomes a function-response event; the tool name comes from
    the tool-call block converted with the assistant message. One instance must
    be used per invocation; the mapping must not be shared across concurrent
    runs.
    """

    def __init__(
        self,
        *,
        invocation_id: str,
        author: str,
        branch: str | None,
    ) -> None:
        self._invocation_id = invocation_id
        self._author = author
        self._branch = branch
        self._call_names: dict[str, str] = {}

    def convert(self, frame: Frame) -> Event | None:
        """Convert one DSH frame into a tRPC event, or ``None`` for non-surface frames."""

        if isinstance(frame, DeltaFrame):
            return Event(
                invocation_id=self._invocation_id,
                author=self._author,
                branch=self._branch,
                content=Content(
                    role="model",
                    parts=[Part(text=frame.text, thought=frame.kind == "reasoning")],
                ),
                partial=True,
            )
        if isinstance(frame, EventFrame):
            return self._session_event(frame)
        return None

    def _session_event(self, frame: EventFrame) -> Event | None:
        data = frame.data
        if frame.event_type == "assistant/message":
            return self._assistant_message_event(frame)
        if frame.event_type == "tool/result":
            part = self._tool_result_part(data)
            if part is None:
                return None
            return Event(
                invocation_id=self._invocation_id,
                author=self._author,
                branch=self._branch,
                content=Content(role="model", parts=[part]),
                partial=False,
            )
        return None

    def _assistant_message_event(self, frame: EventFrame) -> Event | None:
        data = frame.data
        message = data.get("message")
        if not isinstance(message, dict):
            return None
        parts: list[Part] = []
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text" and isinstance(block.get("text"), str):
                    parts.append(Part(text=block["text"]))
                elif block_type == "reasoning" and isinstance(block.get("text"), str):
                    parts.append(Part(text=block["text"], thought=True))
                elif block_type == "tool-call":
                    part = self._tool_call_part(block)
                    if part is not None:
                        parts.append(part)
        if not parts:
            return None
        return Event(
            invocation_id=self._invocation_id,
            author=self._author,
            branch=self._branch,
            content=Content(role="model", parts=parts),
            partial=False,
            usage_metadata=frame.usage_metadata(),
            interrupted=True if data.get("interrupted") is True else None,
        )

    def _tool_call_part(self, block: dict[str, Any]) -> Part | None:
        call_id = block.get("id")
        name = block.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str):
            return None
        arguments = block.get("arguments")
        try:
            args = json.loads(arguments) if isinstance(arguments, str) and arguments else {}
        except json.JSONDecodeError:
            args = {"raw": arguments}
        if not isinstance(args, dict):
            args = {"value": args}
        self._call_names[call_id] = name
        return Part(function_call=FunctionCall(id=call_id, name=name, args=args))

    def _tool_result_part(self, data: dict[str, Any]) -> Part | None:
        message = data.get("message")
        if not isinstance(message, dict):
            return None
        call_id = message.get("toolCallId")
        if not isinstance(call_id, str):
            return None
        texts: list[str] = []
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    texts.append(block["text"])
        response: dict[str, Any] = {"result": "".join(texts)}
        if message.get("isError") is True:
            response["is_error"] = True
        return Part(function_response=FunctionResponse(
            id=call_id,
            name=self._call_names.get(call_id, "tool"),
            response=response,
        ))
