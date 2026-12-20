# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Unit tests for trpc_agent_sdk.code_executors.cube._paths."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from trpc_agent_sdk.code_executors.cube import _paths
from trpc_agent_sdk.code_executors.cube._paths import (
    join_remote,
    normalize_remote_relative,
    shell_quote,
    wrap_stdin_heredoc,
)


# ---------------------------------------------------------------------------
# shell_quote
# ---------------------------------------------------------------------------


class TestShellQuote:

    def test_empty_string_is_empty_pair(self):
        assert shell_quote("") == "''"

    def test_plain_string_is_wrapped(self):
        assert shell_quote("foo") == "'foo'"

    def test_single_quote_is_escaped(self):
        # foo'bar -> 'foo'\''bar'
        assert shell_quote("foo'bar") == "'foo'\\''bar'"

    def test_spaces_preserved_inside_quotes(self):
        assert shell_quote("a b c") == "'a b c'"

    def test_dollar_backtick_and_glob_are_literal(self):
        quoted = shell_quote("$x `y` * | & ; < >")
        assert quoted == "'$x `y` * | & ; < >'"

    def test_double_quote_untouched(self):
        # Single-quoting intentionally keeps double quotes literal.
        assert shell_quote('she said "hi"') == "'she said \"hi\"'"

    def test_unicode_preserved(self):
        assert shell_quote("café🚀") == "'café🚀'"

    def test_newlines_preserved_inside_quotes(self):
        # Heredoc-wrapped payloads depend on \n surviving quoting.
        assert shell_quote("a\nb") == "'a\nb'"

    @pytest.mark.parametrize("raw", [
        "foo",
        "it's",
        "a b",
        "'",
        "''",
        "'''",
        r"\slash",
        "$HOME",
    ])
    def test_bash_roundtrip(self, raw):
        """Bash must interpret ``shell_quote(s)`` back to ``s`` verbatim.

        The implementation's escape style differs from :func:`shlex.quote`
        (we use ``'\\''`` splicing, shlex uses ``'"'"'``) but both must
        be round-trip safe in a real POSIX shell. Drive this through
        ``bash -c 'printf %s <quoted>'`` and assert the output equals
        the original.
        """
        quoted = shell_quote(raw)
        out = subprocess.check_output(
            ["bash", "-c", f"printf %s {quoted}"],
        )
        assert out == raw.encode("utf-8")


# ---------------------------------------------------------------------------
# normalize_remote_relative
# ---------------------------------------------------------------------------


class TestNormalizeRemoteRelative:

    def test_empty_string_rejects(self):
        with pytest.raises(ValueError, match="must not be empty"):
            normalize_remote_relative("")

    def test_whitespace_only_rejects(self):
        with pytest.raises(ValueError, match="must not be empty"):
            normalize_remote_relative("   ")

    def test_empty_string_allow_current(self):
        assert normalize_remote_relative("", allow_current=True) == ""

    def test_whitespace_allow_current(self):
        assert normalize_remote_relative("   ", allow_current=True) == ""

    def test_dot_rejects(self):
        with pytest.raises(ValueError, match="must not be empty"):
            normalize_remote_relative(".")

    def test_dot_allow_current(self):
        assert normalize_remote_relative(".", allow_current=True) == ""

    def test_simple_path(self):
        assert normalize_remote_relative("foo/bar") == "foo/bar"

    def test_normalized_path(self):
        assert normalize_remote_relative("./foo/./bar") == "foo/bar"

    def test_collapses_internal_dotdot(self):
        # foo/../bar collapses to bar and stays in-root.
        assert normalize_remote_relative("foo/../bar") == "bar"

    def test_backslashes_converted_to_slashes(self):
        # Windows-style separators converted to posix.
        assert normalize_remote_relative("foo\\bar") == "foo/bar"

    def test_absolute_path_rejected(self):
        with pytest.raises(ValueError, match="escapes its root"):
            normalize_remote_relative("/etc/passwd")

    def test_dotdot_rejected(self):
        with pytest.raises(ValueError, match="escapes its root"):
            normalize_remote_relative("..")

    def test_dotdot_prefix_rejected(self):
        with pytest.raises(ValueError, match="escapes its root"):
            normalize_remote_relative("../etc/passwd")

    def test_internal_escape_via_dotdot_rejected(self):
        # ``foo/../..`` collapses to ``..``; must be rejected.
        with pytest.raises(ValueError, match="escapes its root"):
            normalize_remote_relative("foo/../..")

    def test_strips_whitespace_before_normalizing(self):
        assert normalize_remote_relative("  foo/bar  ") == "foo/bar"


# ---------------------------------------------------------------------------
# join_remote
# ---------------------------------------------------------------------------


class TestJoinRemote:

    def test_empty_relative_returns_root(self):
        assert join_remote("/a/b", "") == "/a/b"

    def test_basic_join(self):
        assert join_remote("/a/b", "c/d") == "/a/b/c/d"

    def test_collapses_dotdot(self):
        assert join_remote("/a/b", "../c") == "/a/c"

    def test_preserves_absolute_root(self):
        assert join_remote("/ws", "subdir/file.txt") == "/ws/subdir/file.txt"


# ---------------------------------------------------------------------------
# wrap_stdin_heredoc
# ---------------------------------------------------------------------------


class TestWrapStdinHeredoc:

    @pytest.mark.parametrize("payload", [
        b"abc",
        b"abc\n",
        b"abc\n\n",
        b"",
        b"first\nsecond",
        "中文".encode("utf-8"),
        b"it's 100% literal: $HOME \\n `pwd`",
    ])
    def test_text_stdin_roundtrips_through_bash(self, payload):
        cmd = wrap_stdin_heredoc("cat", payload)
        assert subprocess.check_output(["bash", "-c", cmd]) == payload

    @pytest.mark.parametrize("payload", [b"abc", b"abc\n", b"a\x00b", b"abc\xff"])
    def test_stdin_reaches_pipeline_after_workspace_setup(self, payload):
        cmd = wrap_stdin_heredoc("set -e; cd .; LC_ALL=C tr a-z A-Z | cat", payload)
        assert subprocess.check_output(["bash", "-c", cmd], stdin=subprocess.DEVNULL) == payload.upper()

    @pytest.mark.parametrize("command, expected", [
        ("", b""),
        (" \t\n", b""),
        ("# comment only", b""),
        ("echo hi \\", b"hi  \n"),
        ("echo hi |", b""),
        ("echo hi &&", b"hi\n"),
        ("echo hi ||", b"hi\n"),
        ("cat <<'INNER'\nhello\nINNER", b"hello\n"),
        ("cat <<'INNER'\nhello", b"hello\n"),
    ])
    def test_stdin_preserves_shell_command_boundaries(self, command, expected):
        cmd = wrap_stdin_heredoc(command, b"abc\n")
        assert subprocess.check_output(["bash", "-c", cmd], stdin=subprocess.DEVNULL) == expected

    @pytest.mark.parametrize("size", [3, 65536])
    @pytest.mark.parametrize("suffix", [b"", b"\n"])
    def test_stdin_can_be_rewound_with_or_without_final_newline(self, size, suffix):
        payload = b"x" * size + suffix
        probe = (
            "import sys; stream = sys.stdin.buffer; "
            "stream.read(); stream.seek(0); sys.stdout.buffer.write(stream.read())"
        )
        cmd = wrap_stdin_heredoc(f"{shell_quote(sys.executable)} -c {shell_quote(probe)}", payload)
        assert subprocess.check_output(["bash", "-c", cmd]) == payload

    def test_stdin_file_unlinked_before_command_and_status_preserved(self, tmp_path):
        cmd = wrap_stdin_heredoc('ls -A "$TMPDIR"; cat; exit 17', b"abc")
        result = subprocess.run(["bash", "-c", cmd], capture_output=True, env={**os.environ, "TMPDIR": str(tmp_path)})
        assert result.returncode == 17
        assert result.stdout == b"abc"
        assert not list(tmp_path.iterdir())

    def test_stdin_setup_failure_skips_command(self, tmp_path):
        cmd = wrap_stdin_heredoc("echo unexpected", b"abc")
        env = {**os.environ, "TMPDIR": str(tmp_path / "missing")}
        result = subprocess.run(["bash", "-c", cmd], capture_output=True, env=env)
        assert result.returncode != 0
        assert not result.stdout

    def test_basic_structure(self):
        out = wrap_stdin_heredoc("python3", b"print('hi')\n")
        assert "python3" in out
        marker = out.split("<< '", 1)[1].split("'", 1)[0]
        assert marker.startswith("TRPC_STDIN_EOF_")
        assert f"<< '{marker}'\nprint('hi')\n{marker}\n" in out

    def test_marker_prefix_is_stable(self):
        out = wrap_stdin_heredoc("cmd", b"body\n")
        assert "TRPC_STDIN_EOF_" in out

    def test_empty_heredoc_closes_without_a_blank_line(self):
        out = wrap_stdin_heredoc("cmd", b"")
        marker = out.split("<< '", 1)[1].split("'", 1)[0]
        assert f"<< '{marker}'\n{marker}\n" in out

    def test_utf8_payload_preserved(self):
        out = wrap_stdin_heredoc("cmd", "café🚀".encode("utf-8"))
        assert "café🚀" in out

    def test_binary_payload_routed_through_base64(self):
        out = wrap_stdin_heredoc("cat", b"\xff\xfe\x00")
        assert "base64 -d << 'TRPC_STDIN_EOF_" in out
        # Replacement chars (U+FFFD) must NOT appear anywhere in the
        # rendered command — the whole point of the binary path is
        # lossless transport.
        assert "\ufffd" not in out

    def test_binary_payload_byte_perfect_roundtrip_through_bash(self):
        """End-to-end: rendered command must hand binary bytes to stdin verbatim."""
        import tempfile
        from pathlib import Path

        payload = bytes(range(256))  # every byte 0x00..0xff
        with tempfile.TemporaryDirectory() as tmp:
            sink = Path(tmp) / "received.bin"
            cmd = wrap_stdin_heredoc(f"cat > {sink}", payload)
            result = subprocess.run(
                ["bash", "-c", cmd],
                capture_output=True,
                check=True,
            )
            assert result.returncode == 0
            assert sink.read_bytes() == payload

    def test_newline_terminated_utf8_uses_text_fast_path(self):
        out = wrap_stdin_heredoc("python3", "café🚀\n".encode("utf-8"))
        assert "<< 'TRPC_STDIN_EOF_" in out
        assert "base64 -d" not in out

    def test_multiline_payload_preserved(self):
        payload = b"line1\nline2\nline3\n"
        cmd = wrap_stdin_heredoc("cat", payload)
        assert subprocess.check_output(["bash", "-c", cmd]) == payload

    def test_marker_collision_is_resolved(self, monkeypatch):
        """Regression guard for the `while marker in payload` retry.

        Feed ``secrets.token_hex`` a first hex that appears in the
        payload and a second distinct hex. The final marker must be the
        non-colliding one.
        """
        colliding_hex = "aaaaaaaaaaaaaaaa"
        safe_hex = "bbbbbbbbbbbbbbbb"
        calls = {"n": 0}

        def fake_token_hex(nbytes):
            calls["n"] += 1
            return colliding_hex if calls["n"] == 1 else safe_hex

        monkeypatch.setattr(_paths.secrets, "token_hex", fake_token_hex)

        payload = f"TRPC_STDIN_EOF_{colliding_hex}\n".encode()
        out = wrap_stdin_heredoc("cat", payload)
        assert f"<< 'TRPC_STDIN_EOF_{safe_hex}'" in out
        assert subprocess.check_output(["bash", "-c", out]) == payload
        assert calls["n"] >= 2

    def test_binary_marker_collision_with_command_is_resolved(self, monkeypatch):
        """Regression guard for the binary path's command-collision retry.

        On the base64 branch the *payload* can never collide (base64
        alphabet excludes ``_``), but the *wrapper command* can — e.g. a
        multi-line shell function whose body happens to contain the
        chosen literal. Force the first hex to appear in ``command``
        and verify the second, non-colliding hex wins.
        """
        colliding_hex = "cccccccccccccccc"
        safe_hex = "dddddddddddddddd"
        calls = {"n": 0}

        def fake_token_hex(nbytes):
            calls["n"] += 1
            return colliding_hex if calls["n"] == 1 else safe_hex

        monkeypatch.setattr(_paths.secrets, "token_hex", fake_token_hex)

        # Non-UTF-8 payloads use the base64 writer.
        payload = b"\xff\xfe\x00\x80"
        # Embed the colliding marker inside the command itself.
        command = f"cat # TRPC_STDIN_EOF_{colliding_hex} sentinel"
        out = wrap_stdin_heredoc(command, payload)
        # Must use the safe hex on the binary path.
        assert f"base64 -d << 'TRPC_STDIN_EOF_{safe_hex}'" in out
        assert subprocess.check_output(["bash", "-c", out]) == payload
        assert calls["n"] >= 2
