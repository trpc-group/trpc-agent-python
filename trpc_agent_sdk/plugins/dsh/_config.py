# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Framework-level configuration for the DSH agent."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any

# Providers whose ``llm-pi-ai`` route the runtime can generate. Each value is
# the wire protocol written to the generated provider profile.
_MANAGED_PROVIDERS = {
    "openai": "openai-completions",
    "openai-responses": "openai-responses",
    "anthropic": "anthropic-messages",
}


@dataclass(kw_only=True)
class DSHModel:
    """Model selection and gateway settings for one DSH runtime.

    DSH owns the actual model call. This object only tells the runtime which
    provider/model to select and how to reach the gateway; the framework does
    not call the model itself.

    Example:
        >>> DSHModel(
        ...     provider="openai",
        ...     base_url="https://gateway.example/v1",
        ...     model="deepseek-chat",
        ...     api_key=os.environ["GATEWAY_API_KEY"],
        ... )
    """

    provider: str
    """DSH provider id.

    ``openai``, ``openai-responses`` and ``anthropic`` are managed providers:
    the runtime generates an ``llm-pi-ai`` route for them. ``deepseek-official``
    uses the base profile's native route. Any other id must already be
    configured in the user's DSH profile.
    """

    base_url: str | None = None
    """Gateway endpoint.

    Required for managed providers; the runtime writes it to the generated
    route's ``baseURL``. For ``deepseek-official`` it is exported as
    ``DEEPSEEK_BASE_URL`` and may be omitted to use the default endpoint.
    Ignored for profile-managed providers.
    """

    model: str
    """Model id passed to DSH, for example ``deepseek-chat`` or
    ``claude-sonnet-4``."""

    api_key: str | None = field(default=None, repr=False)
    """Gateway credential.

    For managed providers the runtime exports it as ``TRPC_DSH_API_KEY`` and
    the generated route references that name. For ``deepseek-official`` it is
    exported as ``DEEPSEEK_API_KEY``. Ignored for profile-managed providers,
    which read credentials through their own ``apiKeyEnv``. Kept out of
    ``repr``.
    """

    max_tokens: int | None = None
    """Optional output-token limit forwarded to DSH as ``maxTokens``."""

    reasoning_effort: str | None = None
    """Optional reasoning effort forwarded to DSH as ``reasoningEffort``."""

    def __post_init__(self) -> None:
        if not self.provider.strip():
            raise ValueError("DSHModel.provider must not be empty")
        if not self.model.strip():
            raise ValueError("DSHModel.model must not be empty")
        if self.base_url is not None and not self.base_url.strip():
            raise ValueError("DSHModel.base_url must not be empty")
        if self.provider in _MANAGED_PROVIDERS and self.base_url is None:
            raise ValueError(f"DSHModel.base_url is required for provider {self.provider!r}")
        if self.api_key is not None and not self.api_key.strip():
            raise ValueError("DSHModel.api_key must not be empty")
        if self.reasoning_effort is not None and not self.reasoning_effort.strip():
            raise ValueError("DSHModel.reasoning_effort must not be empty")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("DSHModel.max_tokens must be positive")

    def to_spec(self) -> dict[str, Any]:
        """Return the model selection passed to the ``initialize`` handshake."""

        spec: dict[str, Any] = {"provider": self.provider, "model": self.model}
        if self.reasoning_effort is not None:
            spec["reasoningEffort"] = self.reasoning_effort
        if self.max_tokens is not None:
            spec["maxTokens"] = self.max_tokens
        return spec


@dataclass
class DSHConfig:
    """Configuration for one DSHAgent and its DSH subprocess.

    The launch fields mirror the DSH SDK's ``HarnessConfig``. Model selection
    is grouped under :attr:`model` so there is exactly one source of truth.

    Example:
        >>> DSHConfig(
        ...     dsh_home="/data/dsh-home",
        ...     profile="custom",
        ...     model=DSHModel(
        ...         provider="openai",
        ...         base_url="https://gateway.example/v1",
        ...         model="deepseek-chat",
        ...         api_key=os.environ["GATEWAY_API_KEY"],
        ...     ),
        ... )
    """

    dsh_bin: str | None = None
    """Optional path or command name for the ``dsh`` executable.

    ``None`` uses the runtime bundled with the DeepSeek Harness Python SDK.
    """

    dsh_home: str | None = None
    """DSH home directory. Required.

    The user must create the DSH profile under ``<dsh_home>/profiles`` before
    starting the agent. Relative paths are resolved against the Python
    process's current directory.
    """

    profile: str | None = None
    """DSH profile name, not a path. Required.

    The user must create the profile before starting the agent. The runtime
    resolves it as ``<dsh_home>/profiles/<profile>``. For example,
    ``profile="custom"`` with ``dsh_home="/data/dsh-home"`` loads
    ``/data/dsh-home/profiles/custom``.
    """

    patches: tuple[str, ...] = ()
    """Extra DSH patch files.

    They are applied after the user's profile and before the framework's
    temporary patch. Relative paths are resolved against the Python process's
    current directory.
    """

    model: DSHModel | None = None
    """Model selection and gateway settings.

    ``None`` lets the DSH profile choose its default model; no ``llm-pi-ai``
    route is generated.
    """

    runtime_cwd: str | None = None
    """Working directory of the DSH Node.js process.

    It is also the default session cwd for a new DSH session when
    ``custom_dsh_input`` is not configured or leaves ``DSHRunInput.cwd``
    unchanged. ``None`` uses the Python process's cwd.
    """

    env: dict[str, str] = field(default_factory=dict)
    """Extra environment variables for the DSH subprocess.

    The runtime starts from ``os.environ`` and applies this mapping, then
    overrides these reserved names when :attr:`model` sets the corresponding
    field:

    ``TRPC_DSH_API_KEY``
        ``DSHModel.api_key`` for managed providers.
    ``DEEPSEEK_BASE_URL``
        ``DSHModel.base_url`` for ``deepseek-official``.
    ``DEEPSEEK_API_KEY``
        ``DSHModel.api_key`` for ``deepseek-official``.

    Other variables are passed through unchanged. Use them for proxy
    settings and for credentials referenced by a user profile's
    ``apiKeyEnv``.
    """

    initialize_timeout_seconds: float = 30.0
    """Timeout for the initial ``initialize`` handshake, in seconds."""

    request_timeout_seconds: float | None = None
    """Timeout for ``session/trpc-prompt`` and ``session/trpc-jsonl``
    responses, in seconds.

    It measures how long the runtime takes to accept the prompt or return the
    JSONL, not how long the LLM generates. The prompt receipt is returned
    before the turn finishes; the turn continues through notifications until
    ``session.status idle``. Configure the DSH profile's provider timeout for
    the LLM call itself. ``None`` waits indefinitely.
    """

    shutdown_timeout_seconds: float | None = 1.0
    """Timeout for the ``shutdown`` handshake before the subprocess is killed,
    in seconds."""

    def __post_init__(self) -> None:
        if self.dsh_home is None or not self.dsh_home.strip():
            raise ValueError("DSHConfig.dsh_home must not be empty")
        if self.profile is None or not self.profile.strip():
            raise ValueError("DSHConfig.profile must not be empty")
