"""Benchmark target for trpc-agent-python's DSHAgent."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import AsyncIterator

from trpc_agent_sdk.plugins.dsh import DSHAgent
from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import BaseSessionService
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import Part

from trpc_agent_bench.bench import AgentBenchConf
from trpc_agent_bench.bench import AgentHandle
from trpc_agent_bench.bench import AgentTarget
from trpc_agent_bench.bench import ToolsFactory
from trpc_agent_bench.bench import resolve_tools

PROFILE_NAME = "custom"
PROVIDER_NAME = "bench"
MODEL_NAME = "bench-model"
_PROFILE_TEMPLATE = Path(__file__).resolve().parent / "profile"


@dataclass
class PreparedDSHAgent:
    dsh_conf: DSHConfig
    session_service: BaseSessionService
    temp_dir: Path
    agent: DSHAgent | None = None


class DSHAgentHandle(AgentHandle):

    def __init__(
        self,
        *,
        agent: DSHAgent,
        session_service: BaseSessionService,
    ) -> None:
        self.agent = agent
        self.session_service = session_service

    async def run_turn(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        message: str,
    ) -> AsyncIterator[Any]:
        await self._ensure_session(app_name, user_id, session_id)
        runner = Runner(
            app_name=app_name,
            agent=self.agent,
            session_service=self.session_service,
            enable_post_turn_processing=False,
            close_session_service_on_close=False,
        )
        try:
            async for event in runner.run_async(
                    user_id=user_id,
                    session_id=session_id,
                    new_message=Content(parts=[Part.from_text(text=message)]),
            ):
                yield event
        finally:
            await runner.close()

    async def _ensure_session(
        self,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        session = await self.session_service.get_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
        )
        if session is None:
            await self.session_service.create_session(
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
                state={},
            )


class DSHAgentTarget(AgentTarget):
    name = "dsh_agent"
    import_module = "trpc_agent_sdk.plugins.dsh"

    def create_session_service(self) -> BaseSessionService:
        return InMemorySessionService()

    async def prepare(self, *, conf: AgentBenchConf) -> PreparedDSHAgent:
        if conf.base_url is None:
            raise RuntimeError("AgentBenchConf.base_url is not set; call setup() first")

        temp_dir = Path(tempfile.mkdtemp(prefix="trpc-agent-bench-dsh-"))
        session_service = self.create_session_service()
        try:
            profile_dir = temp_dir / "dsh-home" / "profiles" / PROFILE_NAME
            shutil.copytree(_PROFILE_TEMPLATE, profile_dir)
            workspace_dir = temp_dir / "workspace"
            workspace_dir.mkdir()
            dsh_conf = DSHConfig(
                dsh_home=str(temp_dir / "dsh-home"),
                profile=PROFILE_NAME,
                runtime_cwd=str(workspace_dir),
                model=DSHModelProvider(
                    provider=PROVIDER_NAME,
                    api=DSHProviderAPI.OPENAI_COMPLETIONS,
                    base_url=conf.base_url,
                    models=[DSHModel(id=MODEL_NAME)],
                    api_key="bench",
                ),
            )
        except BaseException:
            await session_service.close()
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

        return PreparedDSHAgent(
            dsh_conf=dsh_conf,
            session_service=session_service,
            temp_dir=temp_dir,
        )

    async def instantiate(
        self,
        prepared: PreparedDSHAgent,
        *,
        tools_factory: ToolsFactory,
    ) -> DSHAgent:
        # DSH tools live in the benchmark profile; resolve the factory to keep
        # the target contract and construction timing comparable.
        await resolve_tools(tools_factory)
        return DSHAgent(
            name="bench_dsh_agent",
            description="DSHAgent benchmark target.",
            dsh_conf=prepared.dsh_conf,
        )

    async def handle(
        self,
        prepared: PreparedDSHAgent,
        *,
        tools_factory: ToolsFactory,
    ) -> AgentHandle:
        agent = await self.instantiate(prepared, tools_factory=tools_factory)
        try:
            await agent.init()
        except BaseException:
            await agent.destroy()
            await self.cleanup(prepared)
            raise
        prepared.agent = agent
        return DSHAgentHandle(
            agent=agent,
            session_service=prepared.session_service,
        )

    async def cleanup(self, prepared: PreparedDSHAgent) -> None:
        try:
            if prepared.agent is not None:
                await prepared.agent.destroy()
                prepared.agent = None
        finally:
            try:
                await prepared.session_service.close()
            finally:
                shutil.rmtree(prepared.temp_dir, ignore_errors=True)


TARGET = DSHAgentTarget()
