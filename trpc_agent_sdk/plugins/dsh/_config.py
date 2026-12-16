# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Framework-level configuration for the DSH agent."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from typing import Any


class DSHProviderAPI(str, Enum):
    """Wire protocol used by an ``llm-pi-ai`` provider route."""

    OPENAI_COMPLETIONS = "openai-completions"
    OPENAI_RESPONSES = "openai-responses"
    ANTHROPIC_MESSAGES = "anthropic-messages"
    GOOGLE_GENERATIVE_AI = "google-generative-ai"


@dataclass(kw_only=True)
class DSHModel:
    """One model entry exposed by a :class:`DSHModelProvider` route.

    Example:
        >>> DSHModel(
        ...     id="deepseek-chat",
        ...     reasoning_effort="high",
        ...     max_tokens=4096,
        ... )
    """

    id: str
    """DSH model id passed to provider/model selection, for example
    ``deepseek-chat`` or ``claude-sonnet-4``."""

    max_tokens: int | None = None
    """Optional default output-token limit for this model.

    Written to the provider route's model entry as ``maxTokens``.
    """

    reasoning_effort: str | None = None
    """Optional reasoning effort forwarded to DSH when this model is selected."""

    default: bool = False
    """Whether this model is the default when multiple models are configured.

    A single configured model is always used as the default without modifying
    this flag.
    """

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise ValueError("DSHModel.id must not be empty")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("DSHModel.max_tokens must be positive")
        if self.reasoning_effort is not None and not self.reasoning_effort.strip():
            raise ValueError("DSHModel.reasoning_effort must not be empty")


@dataclass(kw_only=True)
class DSHModelProvider:
    """One ``llm-pi-ai`` provider route and its model catalog.

    ``provider`` is the DSH provider route key, not the wire protocol; the
    protocol is selected by :attr:`api`.

    Example:
        >>> DSHModelProvider(
        ...     provider="team-gateway",
        ...     api=DSHProviderAPI.OPENAI_COMPLETIONS,
        ...     base_url="https://gateway.example/v1",
        ...     models=[DSHModel(id="deepseek-chat")],
        ... )
    """

    provider: str
    """DSH provider route key used by ``providers`` and model selection."""

    api: DSHProviderAPI
    """Wire protocol written to the generated route's ``api`` field."""

    base_url: str
    """Gateway endpoint written to the generated route's ``baseURL``."""

    models: list[DSHModel]
    """Models served by this provider route."""

    api_key: str | None = field(default=None, repr=False)
    """Optional deployment-level credential for this provider route.

    The runtime exports it through a per-provider environment variable and
    references that variable as ``apiKeyEnv``. When omitted, the runtime
    exports the non-secret placeholder ``unused``. A per-turn
    :attr:`DSHRunModel.api_key` overrides this value through the request header
    contributed by ``trpc-jsonrpc-server``. Kept out of ``repr``.
    """

    headers: dict[str, str] = field(default_factory=dict)
    """Optional static request headers written to the provider route.

    Do not put credentials here; use :attr:`api_key` instead.
    """

    def __post_init__(self) -> None:
        if not self.provider.strip():
            raise ValueError("DSHModelProvider.provider must not be empty")
        try:
            self.api = DSHProviderAPI(self.api)
        except (TypeError, ValueError) as exc:
            valid = ", ".join(item.value for item in DSHProviderAPI)
            raise ValueError(f"DSHModelProvider.api must be one of: {valid}") from exc
        if not self.base_url.strip():
            raise ValueError("DSHModelProvider.base_url must not be empty")
        if not self.models:
            raise ValueError("DSHModelProvider.models must not be empty")
        seen_models: set[str] = set()
        for model in self.models:
            if model.id in seen_models:
                raise ValueError(f"DSHModelProvider {self.provider!r} has duplicate model {model.id!r}")
            seen_models.add(model.id)
        if self.api_key is not None:
            self.api_key = self.api_key.strip()
            if not self.api_key:
                raise ValueError("DSHModelProvider.api_key must not be empty")


@dataclass
class DSHRunModel:
    """One concrete provider/model selection passed to DSH.

    ``api_key`` optionally supplies a per-turn credential that overrides the
    provider route's static ``api_key`` or ``headers`` for this invocation.
    The JavaScript server turns it into the protocol-specific auth header and
    never writes it to the DSH session. Kept out of ``repr``.
    """

    provider: str
    model: str
    reasoning_effort: str | None = None
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.provider.strip():
            raise ValueError("DSHRunModel.provider must not be empty")
        if not self.model.strip():
            raise ValueError("DSHRunModel.model must not be empty")
        if self.reasoning_effort is not None and not self.reasoning_effort.strip():
            raise ValueError("DSHRunModel.reasoning_effort must not be empty")
        if self.api_key is not None:
            self.api_key = self.api_key.strip()
            if not self.api_key:
                raise ValueError("DSHRunModel.api_key must not be empty")

    def to_spec(self) -> dict[str, Any]:
        """Return the model selection payload sent to DSH."""

        spec: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
        }
        if self.reasoning_effort is not None:
            spec["reasoningEffort"] = self.reasoning_effort
        if self.api_key is not None:
            spec["apiKey"] = self.api_key
        return spec


@dataclass
class DSHConfig:
    """Configuration for one DSHAgent and its DSH subprocess.

    The launch fields mirror the DSH SDK's ``HarnessConfig``. Provider routes
    and their model catalogs live under :attr:`model`.

    Example:
        >>> DSHConfig(
        ...     dsh_home="/data/dsh-home",
        ...     profile="custom",
        ...     model=DSHModelProvider(
        ...         provider="team-gateway",
        ...         api=DSHProviderAPI.OPENAI_COMPLETIONS,
        ...         base_url="https://gateway.example/v1",
        ...         models=[DSHModel(id="deepseek-chat")],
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

    model: DSHModelProvider | list[DSHModelProvider] | None = None
    """Provider routes and model catalogs generated into ``llm-pi-ai``.

    A single :class:`DSHModelProvider` or a non-empty list of them. ``None``
    lets the DSH profile own the provider routes and default model, and
    generates no ``llm-pi-ai`` route. Per-run ``DSHRunInput.model`` values
    are not validated against a configured catalog in that mode, and per-turn
    ``DSHRunModel.api_key`` overrides are unavailable because the server has
    no provider protocol metadata.

    Configure the provider routes and model catalog before ``DSHAgent.init()``;
    changing them after startup is not supported because the generated DSH
    routes are fixed when the runtime starts.
    """

    runtime_cwd: str | None = None
    """Working directory of the DSH Node.js process.

    It is also the default session cwd for a new DSH session when
    ``custom_dsh_input`` is not configured or leaves ``DSHRunInput.cwd``
    unchanged. ``None`` uses the Python process's cwd.
    """

    env: dict[str, str] = field(default_factory=dict)
    """Extra environment variables for the DSH subprocess.

    The runtime starts from ``os.environ`` and applies this mapping. Provider
    ``api_key`` values are exported through generated, per-provider
    environment variables; providers without ``api_key`` use ``unused``.
    Other variables are passed through unchanged. Use them for proxy settings
    and for credentials referenced by a user profile's ``apiKeyEnv``.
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
        self.default_model()

    def model_provider_list(self) -> list[DSHModelProvider]:
        """Return configured providers normalized to a list."""

        if self.model is None:
            return []
        if isinstance(self.model, DSHModelProvider):
            return [self.model]
        if not self.model:
            raise ValueError("DSHConfig.model list must not be empty")
        return list(self.model)

    def _model_candidates(self) -> list[tuple[DSHModelProvider, DSHModel]]:
        """Return provider/model pairs after validating provider route ids."""

        providers = self.model_provider_list()
        seen_providers: set[str] = set()
        for provider in providers:
            if provider.provider in seen_providers:
                raise ValueError(f"duplicate DSH provider route {provider.provider!r}")
            seen_providers.add(provider.provider)
        return [(provider, model) for provider in providers for model in provider.models]

    def default_model(self) -> DSHRunModel | None:
        """Return the default model selection derived from configuration."""

        candidates = self._model_candidates()
        if not candidates:
            return None

        if len(candidates) == 1:
            provider, model = candidates[0]
        else:
            defaults = [(provider, model) for provider, model in candidates if model.default]
            if len(defaults) != 1:
                raise ValueError("exactly one DSHModel must set default=True")
            provider, model = defaults[0]

        return DSHRunModel(
            provider=provider.provider,
            model=model.id,
            reasoning_effort=model.reasoning_effort,
        )
