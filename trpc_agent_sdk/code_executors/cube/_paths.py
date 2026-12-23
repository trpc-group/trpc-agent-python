# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Pure remote-path and shell-quoting helpers for the Cube package.

No e2b dependency, no ``AsyncSandbox`` reference — these are stateless
string utilities usable by any adapter that targets a Cube/E2B remote
workspace. Lives in its own module so :mod:`._sandbox`, :mod:`._transfer`,
:mod:`._runtime`, and future external adapters (e.g. hermes) can import
them without dragging in the sandbox client or the e2b extra.
"""

from __future__ import annotations

import base64
import posixpath
import secrets

# Random suffix prefix for the bash heredoc marker emitted by
# `wrap_stdin_heredoc`. Chosen to be unlikely to collide with payload
# content while remaining greppable in command logs.
_HEREDOC_MARKER_PREFIX = "TRPC_STDIN_EOF"


def shell_quote(value: str) -> str:
    """Single-quote a string for safe inclusion in a bash command line."""
    if not value:
        return "''"
    return "'" + value.replace("'", "'\\''") + "'"


def normalize_remote_relative(path: str, *, allow_current: bool = False) -> str:
    """Normalize a relative remote path and reject escape attempts.

    Pure remote-path logic: this does not know about any host-side
    workspace and never tries to map host absolute paths to
    workspace-relative ones.
    """
    if not path or not path.strip():
        if allow_current:
            return ""
        raise ValueError("cube remote path must not be empty.")
    normalized = posixpath.normpath(path.strip().replace("\\", "/"))
    if normalized in ("", "."):
        if allow_current:
            return ""
        raise ValueError("cube remote path must not be empty.")
    if normalized.startswith("/") or normalized == ".." or normalized.startswith("../"):
        raise ValueError(f"cube remote path escapes its root: {path}")
    return normalized


def join_remote(remote_root: str, relative: str) -> str:
    """Join a relative path under a remote root and collapse ``..`` components."""
    if not relative:
        return remote_root
    return posixpath.normpath(posixpath.join(remote_root, relative))


def wrap_stdin_heredoc(command: str, stdin: bytes) -> str:
    """Run a Bash script with byte-exact, seekable standard input.

    The e2b SDK's stdin flag cannot carry the input bytes. Stage them in
    the sandbox before the script so the shell parses the script on its
    own, including any comments, pipelines or nested heredocs.
    """
    # The original trailing heredoc completed a dangling operator or
    # supplied an escaped space after a final backslash. A no-op redirect
    # keeps that behavior without attaching the payload to the script.
    if command.endswith("\\") or command.rstrip().endswith(("|", "&&", "|&")):
        command += " <&0"

    # Open the temporary file twice so the read offset stays at zero.
    # The group opens its output before running rm, so the file has no
    # directory entry by the time it contains data or the script runs.
    writer = _stdin_writer(command, stdin)
    return f"""\
__trpc_stdin=$(mktemp) || exit 1
exec < "$__trpc_stdin" || {{ rm -f -- "$__trpc_stdin"; exit 1; }}
{{
    rm -f -- "$__trpc_stdin" || exit 1
    unset __trpc_stdin
    {writer}
}} >| "$__trpc_stdin" || exit 1
{command}"""


def _stdin_writer(command: str, stdin: bytes) -> str:
    """Render a Bash command that writes the exact input bytes to stdout."""
    try:
        payload = stdin.decode("utf-8")
    except UnicodeDecodeError:
        payload = None

    if payload is None or "\x00" in payload:
        # encodebytes wraps at 76 columns and includes the final newline.
        payload = base64.encodebytes(stdin).decode("ascii")
        writer = "base64 -d"
    elif payload and not payload.endswith("\n"):
        # A heredoc would insert a newline before the closing marker.
        return f"printf '%s' {shell_quote(payload)}"
    else:
        writer = "cat"

    marker = f"{_HEREDOC_MARKER_PREFIX}_{secrets.token_hex(8)}"
    while marker in payload or marker in command:
        marker = f"{_HEREDOC_MARKER_PREFIX}_{secrets.token_hex(8)}"
    return f"{writer} << '{marker}'\n{payload}{marker}"
