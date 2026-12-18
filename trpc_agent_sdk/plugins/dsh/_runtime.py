# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""DSH runtime lifecycle and per-turn orchestration."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import yaml

from deepseek_harness import HarnessConfig
from deepseek_harness import JsonObject

from trpc_agent_sdk.log import logger

from ._client import DshClient
from ._config import DSHConfig
from ._config import DSHModel
from ._protocol import ASSISTANT_DELTA_METHOD
from ._protocol import DSHRunInput
from ._protocol import DeltaFrame
from ._protocol import EventFrame
from ._protocol import Frame
from ._protocol import SESSION_EVENT_METHOD
from ._protocol import SESSION_STATUS_METHOD
from ._protocol import TRANSPORT_CLOSED_METHOD
from ._protocol import TRPC_CANCEL_HANDLER
from ._protocol import TRPC_JSONL_HANDLER
from ._protocol import TRPC_PROMPT_HANDLER
from ._protocol import TRPC_STEER_HANDLER
from ._protocol import StatusFrame

_COMMON_PLUGIN_NAMES = (
    "trpc-request-context.mjs",
    "trpc-jsonrpc-server.mjs",
)
_SESSION_BACKEND_PLUGIN = "trpc-session-backend.mjs"
# Every generated route references apiKeyEnv so a per-turn key can override it
# through request headers. When DSHModelProvider.api_key is not set, export a
# non-empty placeholder: DSH credential resolution rejects a missing or empty
# apiKeyEnv value, and some protocols (for example pi-ai
# google-generative-ai) require a non-empty apiKey option before request
# headers are applied. A request without a per-turn DSHRunModel.api_key sends
# this placeholder and fails provider authentication normally.
_PLACEHOLDER_API_KEY = "unused"


def _provider_api_key_env_name(provider: str, used: set[str]) -> str:
    """Return a unique environment variable name for one provider API key."""

    segment = re.sub(r"[^A-Za-z0-9]+", "_", provider).strip("_").upper() or "PROVIDER"
    base = f"TRPC_DSH_{segment}_API_KEY"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _route_model_entry(model: DSHModel) -> dict[str, Any]:
    """Build one ``llm-pi-ai`` route model entry from ``DSHModel``."""

    entry: dict[str, Any] = {"id": model.id}
    if model.max_tokens is not None:
        entry["maxTokens"] = model.max_tokens
    return entry


class DSHRuntime:
    """Own one DSH subprocess and translate prompts into tRPC frames."""

    def __init__(self, dsh_conf: DSHConfig, *, custom_persistent: bool = False) -> None:
        self.dsh_conf = dsh_conf
        self.custom_persistent = custom_persistent
        dsh_home = dsh_conf.dsh_home
        if dsh_home is None or not dsh_home.strip():
            raise ValueError("DSHConfig.dsh_home must not be empty")
        profile = dsh_conf.profile
        if profile is None or not profile.strip():
            raise ValueError("DSHConfig.profile must not be empty")

        self.dsh_home = Path(dsh_home).expanduser().resolve()
        self.profile = profile
        self.profile_dir = self.dsh_home / "profiles" / profile
        self.runtime_cwd = Path(dsh_conf.runtime_cwd or Path.cwd()).expanduser().resolve()

        env = dict(dsh_conf.env)
        self._providers = dsh_conf.model_provider_list()
        used_env_names: set[str] = set()
        self._provider_key_envs: dict[str, str] = {}
        for provider in self._providers:
            env_name = _provider_api_key_env_name(provider.provider, used_env_names)
            self._provider_key_envs[provider.provider] = env_name
            env[env_name] = provider.api_key if provider.api_key is not None else _PLACEHOLDER_API_KEY
        self.env = env

        self._client: DshClient | None = None
        self._framework_dir: Path | None = None

    async def init(self) -> None:
        if self._client is not None:
            return
        if not self.profile_dir.is_dir():
            raise FileNotFoundError(f"DSH profile directory does not exist: {self.profile_dir}")
        if not self.runtime_cwd.is_dir():
            raise FileNotFoundError(f"DSH runtime_cwd does not exist: {self.runtime_cwd}")

        framework_dir = Path(tempfile.mkdtemp(prefix=".trpc-agent-", dir=str(self.profile_dir)))
        try:
            plugin_dir = framework_dir / "plugins"
            plugin_dir.mkdir()
            source_dir = Path(__file__).resolve().parent / "dsh_plugins"
            plugin_names = _COMMON_PLUGIN_NAMES
            if not self.custom_persistent:
                plugin_names = (*plugin_names, _SESSION_BACKEND_PLUGIN)
            for name in plugin_names:
                shutil.copy2(source_dir / name, plugin_dir / name)

            framework_patch = framework_dir / "framework.patch.yml"
            framework_patch.write_text(
                self._framework_patch(
                    plugin_dir,
                    self._build_model_conf(),
                    custom_persistent=self.custom_persistent,
                ),
                encoding="utf-8",
            )

            harness_config = HarnessConfig(
                dsh_bin=self.dsh_conf.dsh_bin,
                profile=self.profile,
                patches=(*self.dsh_conf.patches, str(framework_patch)),
                dsh_home=str(self.dsh_home),
                cwd=str(self.runtime_cwd),
                env=self.env,
                initialize_timeout_seconds=self.dsh_conf.initialize_timeout_seconds,
                request_timeout_seconds=self.dsh_conf.request_timeout_seconds,
                shutdown_timeout_seconds=self.dsh_conf.shutdown_timeout_seconds,
            )
            client = DshClient(harness_config)
            await client.start()
            try:
                selected = self.dsh_conf.default_model()
                model_spec = selected.to_spec() if selected is not None else None
                await client.initialize(
                    cwd=str(self.runtime_cwd),
                    model_spec=model_spec,
                    timeout_seconds=self.dsh_conf.initialize_timeout_seconds,
                )
            except BaseException:
                await client.stop()
                raise
            self._client = client
            self._framework_dir = framework_dir
        except BaseException:
            shutil.rmtree(framework_dir, ignore_errors=True)
            raise

    async def run(self, run_input: DSHRunInput) -> AsyncIterator[Frame]:
        if self._client is None:
            raise RuntimeError("DSHRuntime is not initialized; call DSHAgent.init() first")

        session_id = run_input.session_id
        async with self._client.subscribe(session_id) as queue:
            await self._client.request(
                TRPC_PROMPT_HANDLER,
                run_input.to_params(),
                timeout_seconds=self.dsh_conf.request_timeout_seconds,
            )

            turn_error: str | None = None
            while True:
                notification = await queue.get()
                method = notification.method
                if method == TRANSPORT_CLOSED_METHOD:
                    if turn_error is not None:
                        break
                    raise RuntimeError("DSH runtime transport closed during the turn")
                payload = notification.payload
                frame: Frame | None
                if method == ASSISTANT_DELTA_METHOD:
                    frame = DeltaFrame.from_payload(payload)
                elif method == SESSION_EVENT_METHOD:
                    frame = EventFrame.from_payload(payload)
                    if frame is not None and turn_error is None:
                        turn_error = self._turn_error(frame)
                elif method == SESSION_STATUS_METHOD:
                    frame = StatusFrame.from_payload(payload)
                else:
                    continue
                if frame is None:
                    continue
                yield frame
                if isinstance(frame, StatusFrame) and frame.status == "idle":
                    break

            if turn_error is not None:
                raise RuntimeError(f"DSH turn failed: {turn_error}")

    async def cancel(self, session_id: str) -> bool | None:
        """Ask the DSH server to abort the in-flight turn of one session.

        The request only delivers the abort signal; DSH settles the turn on its
        own and reports ``session.status idle`` like any other turn, so the
        caller keeps consuming notifications until then. The response carries
        ``accepted``: ``True`` means DSH accepted the request, ``False`` means
        the run has already settled, and ``None`` is returned when the request
        failed. A failed request is logged and otherwise ignored: the turn then
        ends on its own.
        """

        if self._client is None:
            raise RuntimeError("DSHRuntime is not initialized")
        try:
            result = await self._client.request(
                TRPC_CANCEL_HANDLER,
                {"sessionId": session_id},
                timeout_seconds=self.dsh_conf.request_timeout_seconds,
            )
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "Failed to request DSH cancellation for session %s",
                session_id,
                exc_info=True,
            )
            return None
        accepted = result.get("accepted")
        if isinstance(accepted, bool):
            return accepted
        logger.warning(
            "DSH cancellation response for session %s must contain a boolean accepted field",
            session_id,
        )
        return None

    async def steer(self, session_id: str, content_blocks: list[JsonObject]) -> bool:
        """Queue one user message into the running turn of one session.

        DSH claims the message at the start of the next step and appends it as
        a ``user/message`` event, so the next model request sees it. Returns
        whether the server still had a running turn to steer. A failed request
        is logged and reported as not accepted.
        """

        if self._client is None:
            raise RuntimeError("DSHRuntime is not initialized")
        try:
            result = await self._client.request(
                TRPC_STEER_HANDLER,
                {
                    "sessionId": session_id,
                    "contentBlocks": content_blocks
                },
                timeout_seconds=self.dsh_conf.request_timeout_seconds,
            )
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "Failed to send DSH steering for session %s",
                session_id,
                exc_info=True,
            )
            return False
        return result.get("accepted") is True

    async def get_jsonl(self, session_id: str) -> str:
        if self.custom_persistent:
            raise RuntimeError("DSHRuntime.get_jsonl is unavailable when custom_persistent=True")
        if self._client is None:
            raise RuntimeError("DSHRuntime is not initialized")
        result = await self._client.request(
            TRPC_JSONL_HANDLER,
            {"sessionId": session_id},
            timeout_seconds=self.dsh_conf.request_timeout_seconds,
        )
        jsonl = result.get("jsonl")
        if not isinstance(jsonl, str):
            raise RuntimeError("session/trpc-jsonl response must contain a string jsonl")
        return jsonl

    async def destroy(self) -> None:
        client = self._client
        self._client = None
        framework_dir = self._framework_dir
        self._framework_dir = None
        try:
            if client is not None:
                await client.stop()
        finally:
            if framework_dir is not None:
                shutil.rmtree(framework_dir, ignore_errors=True)

    def _build_model_conf(self) -> dict[str, Any] | None:
        """Build the ``llm-pi-ai`` routes for all configured model providers."""

        if not self._providers:
            return None

        routes: dict[str, Any] = {}
        for provider in self._providers:
            route: dict[str, Any] = {
                "api": provider.api.value,
                "baseURL": provider.base_url,
                "models": [_route_model_entry(model) for model in provider.models],
            }
            headers = dict(provider.headers)
            route["apiKeyEnv"] = self._provider_key_envs[provider.provider]
            if headers:
                route["headers"] = headers
            routes[provider.provider] = route
        return {
            "id": "llm-pi-ai",
            "config": {
                "providers": routes,
            },
        }

    def _framework_patch(
        self,
        plugin_dir: Path,
        model_conf: dict[str, Any] | None = None,
        *,
        custom_persistent: bool = False,
    ) -> str:

        def uri(name: str) -> str:
            return (plugin_dir / name).resolve().as_uri()

        patch: list[dict[str, Any]] = [{"id": "sdk-jsonrpc-server", "disabled": True}]
        insert: list[dict[str, Any]] = []
        if not custom_persistent:
            patch.append({"id": "session-persistence-jsonl", "disabled": True})
            insert.append({"id": "trpc-session-backend", "name": uri(_SESSION_BACKEND_PLUGIN)})
        provider_apis: dict[str, str] = {}
        if model_conf is not None:
            routes = model_conf["config"]["providers"]
            provider_apis = {provider_name: route["api"] for provider_name, route in routes.items()}
        for plugin_name in _COMMON_PLUGIN_NAMES:
            entry: dict[str, Any] = {
                "id": plugin_name.removesuffix(".mjs"),
                "name": uri(plugin_name),
            }
            if plugin_name == "trpc-jsonrpc-server.mjs":
                entry["config"] = {"providerApis": provider_apis}
            insert.append(entry)
        patch.append({"insert": insert})
        if model_conf is not None:
            patch.append(model_conf)
        return yaml.safe_dump(patch, sort_keys=False, width=10000)

    def _turn_error(self, frame: EventFrame) -> str | None:
        """Return the diagnostic of a failed ``turn/end``, or ``None`` for normal events."""

        if frame.event_type != "turn/end":
            return None
        data = frame.data
        reason = data.get("reason")
        if not isinstance(reason, dict) or reason.get("kind") != "error":
            return None
        error = reason.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str) and message:
                return message
        return "unknown DSH turn error"
