# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.

import asyncio
import sys
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

from trpc_agent_sdk.code_executors import PROGRAM_STATUS_EXITED
from trpc_agent_sdk.code_executors import PROGRAM_STATUS_RUNNING
from trpc_agent_sdk.code_executors import wait_for_program_output
from trpc_agent_sdk.code_executors.local._local_program_session import LocalProgramSession


@pytest.mark.asyncio
async def test_wait_returns_an_interactive_prompt_once(tmp_path):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        "input('ready> ')",
        cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    session = LocalProgramSession(process)
    try:
        prompt = await wait_for_program_output(session, yield_seconds=2, limit=40)
        assert prompt.status == PROGRAM_STATUS_RUNNING
        assert prompt.output == "ready> "
        assert (prompt.offset, prompt.next_offset) == (0, 0)
        assert (await session.poll()).output == ""

        await session.write("ok", newline=True)
        final = await wait_for_program_output(session, yield_seconds=2, limit=40)
        assert final.status == PROGRAM_STATUS_EXITED
        assert final.exit_code == 0
        assert final.output == ""
        assert (final.offset, final.next_offset) == (0, 1)
        assert (await session.log()).output == "ready> "
        assert (await session.run_result()).stdout == "ready> "
    finally:
        await session.close()


@asynccontextmanager
async def _session(max_lines=2):
    # Feed exact chunks without depending on subprocess read boundaries.
    exited = asyncio.get_running_loop().create_future()
    process = Mock(stdin=None, stdout=None, stderr=None, returncode=None)
    process.wait.return_value = exited
    session = LocalProgramSession(process, max_lines=max_lines)
    try:
        yield session
    finally:
        process.returncode = 0
        exited.set_result(0)
        await session.close()


@pytest.mark.asyncio
async def test_poll_tracks_partial_growth_and_keeps_identical_lines():
    async with _session() as session:
        await session._append_output("start\n选择", stream="stdout")
        assert (await session.poll()).output == "start\n选择"
        await session._append_output("> ", stream="stderr")
        assert (await session.log()).output == "start\n选择> "
        assert (await session.poll()).output == "> "

        await session._append_output("ok\n选择> ok\nnext", stream="stdout")
        first = await session.poll(limit=1)
        assert (first.output, first.offset, first.next_offset) == ("ok", 1, 2)
        second = await session.poll(limit=1)
        assert (second.output, second.offset, second.next_offset) == ("选择> ok\nnext", 2, 3)
        assert (await session.poll()).output == ""
        assert (await session.log()).output == "选择> ok\n选择> ok\nnext"


@pytest.mark.asyncio
async def test_poll_keeps_a_second_prompt_across_a_split_crlf():
    async with _session() as session:
        await session._append_output("\nready> \r", stream="stdout")
        first = await session.poll()
        assert first.output == (await session.log()).output
        await session._append_output("\nready> ", stream="stdout")
        assert (await session.poll()).output == "\nready> "
        assert (await session.poll()).output == ""


@pytest.mark.asyncio
async def test_poll_discards_partial_cursor_when_its_line_is_evicted():
    async with _session(max_lines=1) as session:
        await session._append_output("prompt> ", stream="stdout")
        assert (await session.poll()).output == "prompt> "
        await session._append_output("ok\nkept\nnext", stream="stdout")
        poll = await session.poll()
        assert (poll.output, poll.offset, poll.next_offset) == ("kept\nnext", 1, 2)
