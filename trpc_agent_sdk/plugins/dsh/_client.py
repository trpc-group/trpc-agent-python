# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Async bridge over the synchronous DeepSeek Harness HarnessClient."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from deepseek_harness import HarnessClient
from deepseek_harness import HarnessConfig
from deepseek_harness import InitializeResponse
from deepseek_harness import Notification
from pydantic import RootModel

from trpc_agent_sdk.log import logger

from ._protocol import INITIALIZE_HANDLER
from ._protocol import TRANSPORT_CLOSED_METHOD

# ``HarnessClient.request`` requires a Pydantic response model. The DSH
# adapter consumes plain JSON objects, so one generic wrapper covers all
# methods.
_JsonResult = RootModel[dict[str, Any]]


class DshClient:
    """Bridge ``HarnessClient`` notifications into asyncio queues.

    ``HarnessClient`` owns a reader thread for stdout. This class adds one
    daemon thread that drains its notification queue and routes each
    notification to the ``asyncio.Queue`` registered for its ``sessionId``.
    """

    def __init__(self, config: HarnessConfig) -> None:
        self._client = HarnessClient(config)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._notification_thread: threading.Thread | None = None
        self._subscribers: dict[str, asyncio.Queue[Notification]] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        self._client.start()
        self._notification_thread = threading.Thread(
            target=self._notification_loop,
            name="dsh-notification-dispatch",
            daemon=True,
        )
        self._notification_thread.start()
        self._started = True

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        if not self._started:
            raise RuntimeError("DshClient is not started")
        result = await asyncio.to_thread(
            self._client.request,
            method,
            params,
            response_model=_JsonResult,
            timeout_seconds=timeout_seconds,
        )
        return result.root

    @asynccontextmanager
    async def subscribe(self, session_id: str) -> AsyncIterator[asyncio.Queue[Notification]]:
        queue: asyncio.Queue[Notification] = asyncio.Queue()
        with self._lock:
            if session_id in self._subscribers:
                raise RuntimeError(f"DSH session {session_id!r} already has an active subscriber")
            self._subscribers[session_id] = queue
        try:
            yield queue
        finally:
            with self._lock:
                if self._subscribers.get(session_id) is queue:
                    del self._subscribers[session_id]

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stopping.set()
        await asyncio.to_thread(self._client.close)
        thread = self._notification_thread
        if thread is not None:
            thread.join(timeout=2.0)
            if thread.is_alive():
                logger.warning("DSH notification thread did not stop within 2.0s")
        self._notification_thread = None

    async def initialize(
        self,
        *,
        cwd: str,
        model_spec: dict[str, Any] | None,
        timeout_seconds: float,
    ) -> InitializeResponse:
        params: dict[str, Any] = {"cwd": cwd}
        if model_spec is not None:
            params.update(model_spec)
        result = await self.request(
            INITIALIZE_HANDLER,
            params,
            timeout_seconds=timeout_seconds,
        )
        return InitializeResponse.model_validate(result)

    def _notification_loop(self) -> None:
        client = self._client
        loop = self._loop
        if loop is None:
            return
        while not self._stopping.is_set():
            try:
                notification = client.next_notification()
            except BaseException:
                if not self._stopping.is_set():
                    logger.warning("DSH notification loop stopped unexpectedly", exc_info=True)
                self._notify_transport_closed()
                return
            payload = notification.payload
            session_id = payload.get("sessionId") if isinstance(payload, dict) else None
            if not isinstance(session_id, str):
                continue
            with self._lock:
                queue = self._subscribers.get(session_id)
            if queue is None:
                continue
            try:
                loop.call_soon_threadsafe(queue.put_nowait, notification)
            except RuntimeError:
                return

    def _notify_transport_closed(self) -> None:
        loop = self._loop
        if loop is None:
            return
        with self._lock:
            queues = list(self._subscribers.values())
        closed = Notification(method=TRANSPORT_CLOSED_METHOD, payload={})
        for queue in queues:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, closed)
            except RuntimeError:
                return
