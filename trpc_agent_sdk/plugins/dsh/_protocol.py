# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Wire and internal protocol types for the DSH agent."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import Literal

from deepseek_harness import JsonObject

# Request handlers implemented by the dsh runtime plugins.
INITIALIZE_HANDLER = "initialize"  # handshake: cwd + default model
TRPC_PROMPT_HANDLER = "session/trpc-prompt"  # submit one turn
TRPC_CANCEL_HANDLER = "session/trpc-cancel"  # abort the in-flight turn
TRPC_STEER_HANDLER = "session/trpc-steer"  # queue one user message into the running turn
TRPC_JSONL_HANDLER = "session/trpc-jsonl"  # fetch the final session JSONL

# Notifications consumed by DSHRuntime.
ASSISTANT_DELTA_METHOD = "session.assistant.delta"  # streaming text/reasoning delta
SESSION_EVENT_METHOD = "session.event"  # tool call/result, assistant message
SESSION_STATUS_METHOD = "session.status"  # running / idle

# Local sentinel pushed by DshClient when the subprocess transport closes.
TRANSPORT_CLOSED_METHOD = "__trpc_transport_closed__"

TRPC_DSH_SESSION_KEY = "_trpc_dsh_session"


@dataclass
class DSHRunInput:
    """Everything one ``session/trpc-prompt`` call needs.

    ``content_blocks`` uses the same plain-JSON shape as
    ``deepseek_harness.HarnessClient.session_prompt``. The framework converts
    text, inline image/file parts, and base64 data URIs before
    ``custom_dsh_input`` runs; the JS plugin later turns encoded blocks into
    durable attachment references. Other ``file_data`` URIs are skipped with a
    warning.

    ``custom_dsh_input`` adjusts this object in place; the framework always
    sends the object it built. ``jsonl`` is loaded from the tRPC session state
    before the callback runs.

    An empty ``jsonl`` marks the first turn. The JS plugin then calls
    ``ctx.agents.create()`` with ``cwd`` and DSH builds the session header;
    later turns send the stored snapshot back and the runtime resumes it.
    After ``session.status idle``, ``DSHAgent`` fetches the final JSONL through
    ``session/trpc-jsonl`` and writes it back to the tRPC session state. The
    snapshot's header carries the DSH session format version, and the JS backend
    validates it against ``SESSION_FORMAT_VERSION``; Python never carries a
    separate version.

    When ``custom_persistent=True``, the framework leaves ``jsonl`` as
    ``None``. The request omits it and the user's DSH persistence plugin owns
    the session state.

    ``DSHAgent`` validates the final object after ``custom_dsh_input`` runs
    and before the prompt is sent.
    """

    # Stable DSH session id. The framework derives it from the tRPC
    # app/user/session identity, so one tRPC session maps to one DSH session.
    session_id: str

    # DSH content blocks (plain JSON). The framework converts text, inline
    # image/file parts, and base64 data URIs before ``custom_dsh_input`` sees
    # the object; unsupported ``file_data`` URIs are skipped with a warning.
    content_blocks: list[JsonObject]

    # Only used when DSH creates the session on the first turn. Once ``jsonl``
    # carries a header, that header is authoritative.
    cwd: str | None = None

    # Full DSH session snapshot. The framework loads it from
    # ``Session.state[TRPC_DSH_SESSION_KEY]``; ``""`` means a new session and
    # asks the runtime to create one. It is ``None`` only when
    # ``custom_persistent=True``, and the request then omits it. The JSONL
    # header carries the DSH session format version.
    jsonl: str | None = None

    # Business metadata forwarded to ``session/trpc-prompt`` as ``meta``. User
    # JS plugins can read it through ``ctx.get('trpcRequestContext')``.
    meta: dict[str, Any] = field(default_factory=dict)

    def to_params(self) -> dict[str, object]:
        """Map this input onto the ``session/trpc-prompt`` parameters.

        ``DSHAgent`` validates the input before calling this method. Here we
        only map fields: unset optional values are omitted, and ``jsonl``
        (including the empty first-turn string) is passed through as-is.
        """

        params: dict[str, object] = {
            "sessionId": self.session_id,
            "contentBlocks": self.content_blocks,
            "meta": self.meta,
        }
        if self.jsonl is not None:
            params["jsonl"] = self.jsonl
        if self.cwd is not None:
            params["cwd"] = self.cwd
        return params


@dataclass(frozen=True)
class DeltaFrame:
    """Streaming assistant delta from ``session.assistant.delta``."""

    kind: Literal["text", "reasoning"]
    text: str

    @classmethod
    def from_payload(cls, payload: JsonObject) -> DeltaFrame | None:
        """Build a delta frame from one notification payload."""

        kind = payload.get("kind")
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            return None
        if kind == "text":
            return cls(kind="text", text=text)
        if kind == "reasoning":
            return cls(kind="reasoning", text=text)
        return None


@dataclass(frozen=True)
class EventFrame:
    """One ``session.event`` envelope.

    ``data`` is the DSH event payload. It is kept as a JSON object because the
    DSH event union is broad; the agent parses only the event types it
    surfaces.
    """

    event_type: str
    data: JsonObject

    @classmethod
    def from_payload(cls, payload: JsonObject) -> EventFrame | None:
        """Build an event frame from one notification payload."""

        event = payload.get("event")
        if not isinstance(event, dict):
            return None

        event_type = event.get("type")
        data = event.get("data")
        if not isinstance(event_type, str) or not event_type:
            return None
        if not isinstance(data, dict):
            return None
        return cls(event_type=event_type, data=data)


@dataclass(frozen=True)
class StatusFrame:
    """One ``session.status`` notification."""

    # DSH ``agent/status`` only emits these two values.
    status: Literal["idle", "running"]

    @classmethod
    def from_payload(cls, payload: JsonObject) -> StatusFrame | None:
        """Build a status frame from one notification payload."""

        status = payload.get("status")
        if status == "idle":
            return cls(status="idle")
        if status == "running":
            return cls(status="running")
        return None


# Notifications consumed by DSHAgent.
Frame = DeltaFrame | EventFrame | StatusFrame
