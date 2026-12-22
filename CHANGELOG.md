# Changelog

## [1.2.5](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.2.5) (2026-12-22)

### Features

* DSHAgent: Added `DSHAgent` backed by DeepSeek Harness (DSH), wrapping the DSH Python SDK and running the DSH Node.js runtime as a subprocess over stdio JSON-RPC. It converts DSH streaming deltas, assistant messages, and tool results into standard tRPC-Agent events, isolates sessions by `(app_name, user_id, session_id)`, supports per-user workspaces and custom DSH plugins, bridges DSH session JSONL snapshots with the framework `SessionService` (or user-managed persistence via `custom_persistent`), and forwards per-turn metadata to DSH plugins. ([#387](https://github.com/trpc-group/trpc-agent-python/pull/387))
* DSHAgent: Added cancellation support through the `session/trpc-cancel` protocol, settling the active turn to `idle`, persisting the session snapshot, and raising `RunCancelledException` to the Runner. Added the `dsh_agent_with_cancel` example. ([#392](https://github.com/trpc-group/trpc-agent-python/pull/392))
* DSHAgent: Added steering support through the `session/trpc-steer` protocol, allowing steering messages to be injected into a running turn and applied at the next DSH step. Added the `dsh_agent_with_steering` example. ([#393](https://github.com/trpc-group/trpc-agent-python/pull/393))
* DSHAgent: Added telemetry integration with `CustomTraceReporter` and `CustomMetricsReporter`, reporting LLM and tool spans plus normalized token usage and `gen_ai` metrics from converted DSH events. ([#394](https://github.com/trpc-group/trpc-agent-python/pull/394))
* DSHAgent: Added multi-provider and multi-model configuration with `DSHModelProvider`, `DSHModel`, `DSHProviderAPI`, and per-turn model selection with `DSHRunModel` and `DSHRunInput.model`; the default model is selected by `DSHModel(default=True)`, and profiles remain the fallback when `DSHConfig.model` is unset. ([#395](https://github.com/trpc-group/trpc-agent-python/pull/395))
* DSHAgent: Added per-turn API key support with `DSHRunModel.api_key` and `custom_dsh_input`, applying protocol-specific auth headers in the DSH runtime while keeping credentials out of the DSH session. Added the `dsh_agent_with_custom` example with dual-model, per-user API key, and request metadata routing. ([#396](https://github.com/trpc-group/trpc-agent-python/pull/396))
* DSHAgent: Added read-only `before_model_callback`, `after_model_callback`, `before_tool_callback`, and `after_tool_callback` callbacks triggered from converted tRPC events, plus the `dsh_agent_with_callbacks` example. ([#399](https://github.com/trpc-group/trpc-agent-python/pull/399))

### Docs

* Added the DSHAgent design and usage documentation, including deployment comparison, architecture, and sequence diagrams, and guides for custom plugins, request metadata, dynamic model routing, cancellation, steering, callbacks, and API keys. ([#402](https://github.com/trpc-group/trpc-agent-python/pull/402))

### Internal

* Added the `dsh.base` benchmark target with DSHAgent benchmarks and results, and expanded regression coverage for DSH runtime lifecycle, session persistence, cancellation, steering, telemetry, model routing, API keys, and callbacks. ([#402](https://github.com/trpc-group/trpc-agent-python/pull/402))

## [1.2.4](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.2.4) (2026-12-18)

### Bug Fixes

* Filter: Re-raised `event.error` in `run_stream_filters` instead of yielding `None`, so exceptions from filters and stream handles now propagate to the caller. ([#391](https://github.com/trpc-group/trpc-agent-python/pull/391))
* Model: Passed `reasoning_content` back to thinking models on subsequent turns. Explicitly enabled reasoning keeps it on every assistant message (using an empty string on turns without reasoning), explicitly disabled reasoning strips it, and the default follows the model's own chain of thought. DeepSeek, Hunyuan, GLM, and Kimi now receive the reasoning content required for tool-call continuations, and reasoning-only turns are kept. ([#390](https://github.com/trpc-group/trpc-agent-python/pull/390))

## [1.2.3](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.2.3) (2026-12-09)

### Bug Fixes

* MCP: Fixed agent execution failures when MCP tool definitions declare non-string enum values. Integer and boolean enum values are now converted to `genai.Schema` correctly, and enum types are preserved when MCP tools are converted into LLM tool schemas. ([#386](https://github.com/trpc-group/trpc-agent-python/pull/386))

### Internal

* Added regression coverage for MCP tool schema conversion across OpenAI, Anthropic, JSON/XML tool prompts, CodeAct, and Tool Search paths.

## [1.2.2](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.2.2) (2026-11-26)

### Features

* Cancel/Steering: Reworked cancellation into a shared control plane with single-process and fork-based multi-worker support, using Unix Socket signals across workers. Added a pluggable `CancelManager` via `set_cancel_manager()`, unified `Status` results, steering checkpoints across `LlmAgent`, and corrected A2A/AG-UI cancellation handling. See `docs/design/03-cancel-steering.md` for the design and deployment guidance. ([#377](https://github.com/trpc-group/trpc-agent-python/pull/377))
* ClaudeAgent: Added steering support while a Claude turn is running. Steering is forwarded to the CLI around tool calls, and steering that arrives after the final model call continues the run as a new loop instead of being dropped. Added the `claude_agent_with_steering` example. ([#378](https://github.com/trpc-group/trpc-agent-python/pull/378))
* LangGraphAgent: Added steering support and the `langgraph_agent_with_steering` example with documentation. ([#379](https://github.com/trpc-group/trpc-agent-python/pull/379))

### Bug Fixes

* Trace: Filtered framework-internal state keys from state-change telemetry so only user-visible state updates are reported. ([#376](https://github.com/trpc-group/trpc-agent-python/pull/376))
* A2A: Fixed remote cancellation when the client cancels after the initial `Task` but before the first status or artifact event by reading the task ID from the initial `Task.id` field. ([#380](https://github.com/trpc-group/trpc-agent-python/pull/380))

### Docs

* Added the Cancel/Steering design document, Chinese and English cancel/steering guides, and runnable examples for `LlmAgent`, `ClaudeAgent`, `LangGraphAgent`, A2A, AG-UI, and multi-worker deployments.

### Internal

* Added regression coverage for cancel managers, cleanup, runner cancellation, and steering, and expanded multi-worker benchmark coverage.

## [1.2.1](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.2.1) (2026-11-06)

### Features

* Memory: Added `TencentDBMemoryService` for the TencentDB Agent Memory V3 HTTP API, with incremental conversation writes, service/team/agent/user/session isolation, and concurrent L1 atomic, L2 scenario, and L3 core recall that falls back to L0 conversation search. Added local and Tencent Cloud configuration examples and regression coverage. ([#347](https://github.com/trpc-group/trpc-agent-python/pull/347), [#355](https://github.com/trpc-group/trpc-agent-python/pull/355))
* Memory: Added `HyMemoryService` for Hy-Memory Chat, Working, and Coding memory, including incremental event storage, tool-call trace conversion, cross-session recall, request-level routing and isolation, default or agentic search, optional dependency support, and a remote BGE-M3 embedder example. ([#362](https://github.com/trpc-group/trpc-agent-python/pull/362))
* Tools: Added `ToolSearchToolSet` for on-demand tool discovery and loading, with keyword and semantic retrieval, Native and Dispatch invocation, Namespace routing, Session State, permission filtering, dynamic MCP refresh and declaration cleanup, configurable validation tolerance, embedding usage reporting, and pluggable vector storage. ([#368](https://github.com/trpc-group/trpc-agent-python/pull/368))
* Model: Added normalized `finish_reason` and provider-native `finish_reason_raw` fields to `LlmResponse` for OpenAI, Anthropic, and LiteLLM responses, and included them in telemetry traces. ([#370](https://github.com/trpc-group/trpc-agent-python/pull/370))
* Benchmark: Added the `trpc_agent_bench` framework benchmark suite, using a mock OpenAI server to measure import, construction, single- and multi-turn Agent loops, sequential and parallel tool execution, concurrency, and memory without real model latency. ([#366](https://github.com/trpc-group/trpc-agent-python/pull/366))

### Bug Fixes

* Agent: Fixed failed `set_model_response` schema validation being mistaken for a final structured response; validation errors now return to the model so it can retry within the configured run limits. ([#369](https://github.com/trpc-group/trpc-agent-python/pull/369))
* Skill: Fixed quoted strings in Skill shell commands being interpreted as executable command tokens and incorrectly rejected by the command safety check. ([#349](https://github.com/trpc-group/trpc-agent-python/pull/349))
* Skill: Preserved files produced by `skill_exec` as artifacts and added a runnable Skill execution example covering stdin and generated output. ([#356](https://github.com/trpc-group/trpc-agent-python/pull/356))
* Skill: Restored `SkillToolSet.tool_filter` application when tools are retrieved so request-specific tool selection remains effective. ([#357](https://github.com/trpc-group/trpc-agent-python/pull/357))
* Skill: Applied repository-provided Skill environment variables consistently to both `skill_run` and `skill_exec`, while preserving explicit and non-empty host environment precedence. ([#360](https://github.com/trpc-group/trpc-agent-python/pull/360))
* Skill: Removed unintended quotation marks and template indentation from Skill selection and listing guidance injected into system instructions. ([#367](https://github.com/trpc-group/trpc-agent-python/pull/367))

### Docs

* Added English and Chinese guides, configuration references, and runnable examples for TencentDB Agent Memory, Hy-Memory, Tool Search, framework benchmarking, and Skill execution.

### Internal

* Expanded regression coverage for memory adapters and layered recall, Tool Search modes and dynamic MCP behavior, benchmark infrastructure, finish-reason normalization, Skill filtering and execution, and structured-output retries.

## [1.2.0](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.2.0) (2026-09-23)

### Features

* CodeAct: Added an optional `LlmAgent` execution mode that lets models orchestrate tools with Python code, retain large tool results locally by reference, and generate, approve, persist, and reuse user-defined function implementations. ([#341](https://github.com/trpc-group/trpc-agent-python/pull/341))
* Tools: Added `OpenAPIToolSet` for converting OpenAPI 3.x operations into Agent tools, with schema conversion, operation filtering, asynchronous HTTP execution, authentication and static-header support, host allowlists, and explicit lifecycle management. ([#343](https://github.com/trpc-group/trpc-agent-python/pull/343))
* Code Execution: Added `TencentAGSClientConfig` so Cube workspaces can connect to Tencent Cloud Agent Sandbox while preserving the provider-neutral Cube client and runtime. Configuration supports endpoint precedence, API key validation control, request timeouts, and sandbox creation metadata. ([#340](https://github.com/trpc-group/trpc-agent-python/pull/340))

### Bug Fixes

* Tools: Preserved the invocation ID when merging parallel function responses so merged responses are not incorrectly filtered in `INVOCATION` mode. ([#342](https://github.com/trpc-group/trpc-agent-python/pull/342))
* Code Execution: Preserved binary files collected from workspaces without lossy UTF-8 replacement decoding; callers can now recover the original bytes from Base64-backed collected content. ([#344](https://github.com/trpc-group/trpc-agent-python/pull/344))
* Storage: Enforced configured maximum key lengths consistently across file-storage operations, validated positive limits, switched session filenames to fixed-length SHA-256 paths, and added automatic migration for legacy plaintext filenames and historical directories. ([#345](https://github.com/trpc-group/trpc-agent-python/pull/345))
* Examples: Fixed Advanced Memory examples to read their configuration from environment variables correctly. ([#338](https://github.com/trpc-group/trpc-agent-python/pull/338))

### Docs

* Added English and Chinese guides and runnable examples for CodeAct, OpenAPI tools, and Tencent Cloud Agent Sandbox configuration.

### Internal

* Expanded regression coverage for CodeAct, OpenAPI conversion and HTTP behavior, Tencent AGS configuration, parallel tool-response merging, binary workspace collection, and file-storage migration.

## [1.1.21](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.21) (2026-09-15)

### Features

* Memory: Split Advanced Memory into two independently configurable capabilities: Session Compact under `trpc_agent_sdk.sessions.compact` and long-term memory tools under `trpc_agent_sdk.tools.advanced_memory`. Session Compact now exposes common summarizer/manager abstractions, supports `BEFORE_MODEL` and `AFTER_TURN` triggers, and keeps the existing `SessionSummarizer`, `SessionSummary`, and `SummarizerSessionManager` exports as aliases for the default implementation. ([#336](https://github.com/trpc-group/trpc-agent-python/pull/336))
* Memory: Added a standalone `AdvancedMemory` integration and `AdvancedMemoryToolSet` with explicit `save_memory`, `read_memory`, and `list_memory_index` tools, tenant/session-scoped storage resolution, bounded index injection, optional relevance-based preload, freshness metadata, and local, Redis, or SQL storage backends. ([#336](https://github.com/trpc-group/trpc-agent-python/pull/336))
* Memory: Reworked advanced context compaction as a Session Service capability, retaining staged tool-result budgeting, history snipping, micro-compaction, token tracking, LLM auto-compaction, and structured session-memory extraction without requiring a session-service wrapper. Compressed raw events can be retained through `SessionServiceConfig.store_historical_events`, and summary anchors are preserved when limiting the model-facing history. ([#336](https://github.com/trpc-group/trpc-agent-python/pull/336))
* Model: Added `OpenAIModel.response_metadata_extractor` for allowlisted, JSON-serializable fields returned by OpenAI-compatible providers. Extracted values are exposed under `provider_response_metadata` on the final `LlmResponse` and trace for Chat Completions and Responses API calls, including streaming responses. ([#328](https://github.com/trpc-group/trpc-agent-python/pull/328))
* Skill: Added `SkillToolSetWithDynamicTools` and made skill-declared tool discovery optional, allowing applications to omit `skill_list_tools` / `skill_select_tools` when dynamic tool selection is not needed. Clarified that `skill_list_tools` lists tools declared by one skill rather than every tool available to the Agent. ([#323](https://github.com/trpc-group/trpc-agent-python/pull/323))

### Bug Fixes

* Code Execution: Prevented executable-code parts and fenced code found in model thinking content from being treated as code to run; only visible model output is now eligible for automatic execution. ([#327](https://github.com/trpc-group/trpc-agent-python/pull/327))
* Storage: Fixed MySQL session timestamp comparisons losing microsecond precision by compiling database-generated timestamps as `CURRENT_TIMESTAMP(6)`, while preserving the native `now()` behavior for PostgreSQL and SQLite. ([#322](https://github.com/trpc-group/trpc-agent-python/pull/322))
* Sessions: Removed session summaries from system instructions so compressed context has a single model-facing source in session history, avoiding duplicated summary tokens and inconsistent behavior after process restarts. ([#336](https://github.com/trpc-group/trpc-agent-python/pull/336))

### Docs

* Memory: Added runnable Advanced Memory examples for local, Redis, and SQL long-term-memory storage, plus an advanced session summarizer example and updated configuration guidance. ([#336](https://github.com/trpc-group/trpc-agent-python/pull/336))
* Model: Added English and Chinese documentation and a runnable example for extracting provider-specific response metadata. ([#328](https://github.com/trpc-group/trpc-agent-python/pull/328))
* Skill: Updated English and Chinese Skill documentation and examples for static versus dynamic skill tool exposure. ([#323](https://github.com/trpc-group/trpc-agent-python/pull/323))

### Internal

* Memory: Removed the former `trpc_agent_sdk.advanced_memory`, `AdvancedMemoryService`, and `AdvancedMemorySessionService` layout in favor of the new Session Compact and standalone Advanced Memory APIs; applications importing those old paths should migrate to `trpc_agent_sdk.sessions.compact` and `trpc_agent_sdk.tools.advanced_memory`. ([#336](https://github.com/trpc-group/trpc-agent-python/pull/336))
* Testing: Expanded coverage for Session Compact, summary retention across InMemory/Redis/SQL services, provider metadata extraction, thought-code execution safety, MySQL timestamp precision, and dynamic Skill tools.

## [1.1.20](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.20) (2026-09-01)

### Features

* A2A: Added A2A 1.0 support through the new `a2a-v1` optional extra and `trpc_agent_sdk.server.a2a_v1` package, including agent services, remote agents, Agent Card discovery, artifact-first streaming, task cancellation, and compatibility bridging for legacy A2A 0.3 peers. Existing A2A 0.3 integrations remain supported without code changes.
* Memory: Added the optional Advanced Memory subsystem for file-backed long-term and session memory, including `AdvancedMemory`, transcript persistence, structured session-memory extraction, memory freshness metadata, and `save_memory`, `read_memory`, and `list_memory_index` tools.
* Memory: Added a staged context-management pipeline with bounded long-term-memory injection, oversized tool-result spill and preview, history trimming, micro-compaction, LLM-driven auto-compaction, token-aware context budgets, relevant-memory preloading, and cross-event-loop session coordination.
* Runner: Added automatic binding and session-service wrapping when Advanced Memory services are supplied, allowing the Advanced Memory context pipeline to integrate through the existing `session_service` and `memory_service` interfaces.

### Bug Fixes

* Model: Fixed OpenAI 3.x with httpx 2.x raising stream-close errors after the SSE `[DONE]` marker in Chat Completions and Responses API streaming.

### Docs

* A2A: Added English and Chinese A2A 1.0 documentation and runnable examples for basic agents, multi-turn tool use, remote cancellation, and agent transfer.
* Memory: Added an Advanced Memory example and comprehensive coverage for storage, transcripts, extraction, context budgeting, compaction, preload, and coordination behavior.

### Internal

* Memory: Reorganized Advanced Memory implementation modules behind a smaller public API and strengthened configuration validation while preserving lazy exports from the memory, session, and tools packages.

## [1.1.19](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.19) (2026-08-21)

Version bump to keep the `main` and `r0.1` branches in sync; carries forward the fixes already included in 1.1.18 (LLM streaming interruption span fixes and CI extension package installation).

## [1.1.18](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.18) (2026-08-21)

### Bug Fixes

* Telemetry: Fixed `agent_run` and runner spans misreporting success with empty output when LLM streaming output was interrupted mid-stream (network interruption, model business error, or a retry-swallowed failure on a later turn after a tool call).
  * Error responses no longer clear the partial text already streamed; the span is now marked as failed and the accumulated output is preserved with an `[INTERRUPTED]` prefix.
  * In multi-turn runs, the interrupted text is appended after already-collected turn content instead of being dropped.
  * The `call_llm` span's `llm_response` attribute now also backfills the already-streamed content when the retry layer converts a raised exception into a terminal error response.

### Internal

* CI: Added extension package installation to `pipeline_test/run_all_examples.sh` so the full set of examples can be run in CI.

## [1.1.17](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.17) (2026-08-19)

### Features

* Telemetry: Langfuse export now preserves user-defined span attributes. Fields prefixed with `langfuse` are passed through as-is; other custom attributes are collected into metadata so teams can observe custom instrumentation alongside built-in trace data.

### Bug Fixes

* AG-UI: Fixed AGUI connections being closed too early when an `AgentNode` emitted an error `Event`. The server no longer sends `RunErrorEvent` immediately on the first error event; it waits until the final event carries an error after the agent run has finished. This allows agents such as `GraphAgent` to continue executing subsequent nodes instead of terminating the client connection prematurely.
* Telemetry: Fixed four classes of span status and output loss during agent interruption or failure:
  * Runner initialization failures now report error status through `trace_runner()` even when `InvocationContext` is not yet available (`invocation_context` is optional), while still writing the remaining runner business attributes.
  * LLM call failures converted by the retry layer into `LlmResponse(error_code=...)` are no longer recorded as successful spans; trace reporting now checks `llm_response.error_code`.
  * External cancellation via `asyncio.CancelledError` now marks the root invocation span as failed and preserves accumulated partial streamed text instead of leaving the span successful with missing output.
  * `GeneratorExit` during generator shutdown now backfills partial streamed text into `agent_action`, preventing already emitted content from being lost when the client disconnects or the stream is closed early.

### Internal

* Build: Optimized installation speed for faster dependency setup and project bootstrap.

## [1.1.16](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.16) (2026-08-11)

### Features

* Model: Added OpenAI Responses API support in `OpenAIModel`, including streaming, tool calls, and related adapter integration, so agents can use the Responses API alongside existing chat-completions flows.
* Graph: Strengthened `GraphAgent` human-in-the-loop support and resume behavior, including clearer HITL event handling, checkpoint recovery, and AG-UI integration updates for interrupted graph runs.
* Agent: Added configurable run limits for `LlmAgent` through `AgentRunLimits`, allowing callers to cap total turns, LLM calls, and tool calls and fail fast when a budget is exceeded.
* Eval/Optimization: Added an evaluation-and-optimization closed loop, covering pipeline config validation, standardized evaluation, failure attribution, case diff analysis, gate/budget decisions, real optimizer write-back, atomic report publishing, audit indexing, and offline model / trace replay validation.
* Examples: Added `examples/optimization/eval_optimize_loop` for the evaluation-optimization workflow and `examples/llmagent_with_limit` for demonstrating agent run limits.

### Bug Fixes

* Tools: Fixed `BashTool` whitelist validation so every executable segment in standalone commands, pipelines, and compound shell syntax (`;`, `&&`, `||`, newlines, background `&`) is checked. Heredoc bodies are treated as data, and unverifiable substitution syntax now fails closed.
* Code Execution: Deferred `docker` and `python-magic` imports to first use, preventing import-time hangs or crashes on Windows and other environments without Docker Desktop or libmagic installed.
* Telemetry: Fixed missing trace reporting when LLM calls are cancelled with `GeneratorExit` after a client disconnects during deployed service runs.
* Eval/Optimization: Hardened report publishing, credential redaction, telemetry completeness, and config snapshot handling so optimization artifacts do not leak secrets or publish partial state.

### Docs

* Docs: Added English and Chinese documentation for OpenAI Responses API usage, GraphAgent HITL/resume behavior, and `LlmAgent` run-limit configuration.

### Internal

* CI: Optimized code-review prompt output to reduce blocking review noise.
* CI: Improved full pipeline example execution coverage in `pipeline_test/run_all_examples.sh`.
* Code Execution: Follow-up lazy-import fixes for Docker CLI helpers and content-type detection, including thread-safe magic probing and test compatibility updates.

## [1.1.15](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.15) (2026-08-03)

### Features

* Tools: Added a Tool Script Safety Guard that scans Bash / Python scripts before execution and returns `allow` / `deny` / `needs_human_review`. It covers dangerous commands, sensitive path access, dependency installs, unknown network calls, and privilege escalation, and can be enabled on `BashTool`, local code executors, Skill, and MCP tool flows.
* Tools: Added configurable safety policies, custom rule registration, JSONL audit logs, and telemetry attributes so teams can tune what to block, what to review, and how to observe safety decisions.
* Testing: Added a Session / Memory / Summary multi-backend replay consistency framework. The same agent trajectories can be replayed on InMemory, SQLite, and optional Redis backends to compare events, state, memory, and summary results, with known SQLite summary drift reported instead of silently ignored.
* Examples: Added a Skill-based code review agent example, including sandbox execution, review report generation, and policy filters for reviewing diffs / repositories more safely.
* Examples: Added PostgreSQL storage support to the code review agent example, so review records can be persisted beyond the default SQLite backend.
* Examples: Added pytest configuration and failure fallback handling for evaluation examples, making evaluation runs more resilient when individual cases fail.

### Bug Fixes

* Tools: Fixed `ToolSafetyFilter` only scanning the first non-empty script-like argument. It now scans all recognized fields such as `script` / `code` / `command` / `cmd` / `python_code` / `bash_code` / `code_blocks`, including mixed-language requests, so a safe earlier field can no longer hide a later dangerous command.
* Tools: For unknown-language segments, keep running Bash rules but only merge Python findings when AST parsing succeeds. This avoids `PY_PARSE_ERROR_REVIEW` false positives that could block safe Bash scripts under strict review mode.
* Model: Fixed Hunyuan hy3 conversations breaking the thinking chain when later turns omitted thinking content. Thinking text is now preserved when the model requires it for follow-up calls.
* Model: Fixed tool calls being dropped when the model returned invalid JSON tool arguments. The SDK now tries `json_repair` first, and if repair fails it returns a parameter error to the agent instead of silently discarding the call.
* Telemetry: Fixed missing traces for model retries and model call failures. Retry attempts and failure details are now recorded on the corresponding spans.

### Docs

* Docs: Added Tool Script Safety Guard design notes, policy examples, response schema examples, and a real-agent demo covering Tool / Skill / MCP / CodeExecutor allow-review-deny scenarios.
* Docs: Expanded replay consistency README and implementation notes, including positive consistency checks and negative injection detection cases.

## [1.1.14](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.14) (2026-07-24)

### Features

* Telemetry: Added support for reporting model thinking text inside a dedicated `<trace_think>` block, making it easier to distinguish reasoning content from normal response text while keeping the existing trace format compatible.
* Sessions: Added Redis Cluster-backed session and memory services, allowing deployments that use Redis Cluster to persist conversation sessions and long-term memory through the same service interfaces as existing storage backends.
* Storage: Formatted Redis Cluster session and memory service code to keep the new implementation consistent with the repository style.
* Examples/Docs: Added a script for running with `uv` on macOS and updated the related installation docs and README instructions, making the macOS setup path easier to follow.

## [1.1.13](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.13) (2026-07-17)

### Features

* Plan Mode: Added Claude Code-style Plan Mode (`setup_plan` / `PlanToolSet`), so agents can enter a design-and-approval phase before implementation. Supports model-initiated entry via `enter_plan_mode` and user/UI-driven entry through session state, with plan drafting (`update_plan_content`), clarifying questions, approval gating (`exit_plan_mode`), and write-tool restrictions while planning.
* Tools: Added Tavily as a provider for `WebSearchTool` and `WebFetchTool`. Search can return LLM-ready answers plus optional image hits; fetch can use Tavily Extract as an alternative to direct HTTP fetching.
* AG-UI: Expanded long-running tool discovery so nested `ToolSet` tools (including Plan Mode tools) are recognized during AG-UI runs, and tool names can be resolved from session history when the client payload only carries a tool call id.

### Bug Fixes

* AG-UI: Fixed session state updates from the AG-UI protocol not being persisted. State-change events are now appended as non-partial events so session services apply them correctly.
* Runner: Avoided repeated string concatenation while accumulating streaming partial text. Partial chunks are kept as a list and joined only when cancellation cleanup needs the full text.
* Examples: Fixed a few example agents (LangGraph and Mem0) so the full example pipeline can run more reliably.

### Docs

* Docs: Added English and Chinese Plan Mode guides, plus dedicated pages for TodoWrite, Task, and Goal tools.
* Docs: Documented Tavily configuration and usage for web search and web fetch.
* Examples: Added `plan_mode` and `plan_mode_with_goal_and_task` AG-UI examples for trying Plan Mode end to end.

### Internal

* CI: Added a GitHub Actions release workflow for publishing releases.
* CI: Added code-review helper prompts and scripts under `.github/code_review/`.
* CI: Added `pipeline_test/run_all_examples.sh` to drive the full examples pipeline more consistently.

## [1.1.12](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.12) (2026-07-10)

### Features

* Agent: Added support for dynamically created sub-agents to forward runtime events directly into the parent agent event stream, so callers can observe child-agent progress, tool activity, and final outputs without waiting for the whole delegated task to finish.
* Agent: Added dynamic sub-agent creation support, allowing agents to create and use child agents at runtime for more flexible task decomposition and delegation.
* Goal: Added Goal support aligned with the Go implementation, giving agents a structured way to carry task objectives through the execution flow.
* A2A: Added optional `app_name` support to `TrpcA2aAgentService`, allowing the Runner app identity to differ from the exposed A2A service name while keeping the existing `service_name` fallback behavior.
* Session: Updated `list_sessions()` so `user_id` can be omitted. When `user_id=None`, InMemory, SQL, Redis, and Eval session services now return all sessions under the specified `app_name` without loading session events.
* Skill: Added the `skills_hub` module to support centralized skill discovery and management.

### Bug Fixes

* Graph: Fixed `GraphAgent` `AgentNode.last_response` so it no longer records thinking text or intermediate tool-call round text as the node's final response. The graph now uses `Event.is_final_response()` and removes thinking content before saving the last response.
* A2A: Fixed internal pipeline example scripts and paths so the example workflow can be triggered and run with the expected files.
* Docs: Fixed README optional dependency installation commands by quoting extras, removing extra spaces, and normalizing package-extra casing so shell parsing works correctly.

### Docs

* Docs: Added MkDocs site entry pages and navigation for the existing English and Chinese documentation, plus a GitHub Pages workflow so the README documentation badge can point to a published documentation site.
* Docs: Added documentation and test coverage for listing sessions across all users under an app by passing `user_id=None`.

### Internal

* CI: Added and adjusted internal pipeline test trigger files used by repository automation.

## [1.1.11](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.11) (2026-06-26)

### Features

* Model: Added SDK-managed model retry support for `OpenAIModel`, `AnthropicModel`, and `LiteLLMModel`, including `ModelRetryConfig`, `ExponentialBackoffConfig`, provider-aware retry decisions from headers / HTTP status / SDK exceptions, `Retry-After` and `retry-after-ms` handling, and full-jitter exponential backoff. Streaming retries are guarded so the SDK only replays a model call before any user-visible content has been emitted, avoiding duplicated partial text or tool calls.
* Model: Refactored HTTP client lifecycle management around `http_client_provider_factory`, adding explicit temporary and shared HTTP client providers plus `close_shared_http_clients()` so callers can choose per-request clients by default or opt in to connection reuse with bounded `httpx.AsyncClient` pooling. OpenAI and Anthropic model tests and documentation were updated to cover provider-owned client injection and cleanup behavior.
* Tools: Added a Claude Code-style `TodoWriteTool` that lets agents maintain a structured todo list in branch-scoped session state, with validation for complete-list replacement, unique items, and at most one `in_progress` item. Added examples for normal todo usage and human-in-the-loop todo workflows.
* Tools: Added `TaskToolSet` with `task_create`, `task_update`, `task_get`, and `task_list` tools, providing persistent structured task boards with server-assigned task ids, status updates, dependency edges, and single-in-progress enforcement. Added task tool examples and unit coverage for task lifecycle behavior.
* Skill: Added `LinkSkillStager` and renamed the file-system stager module from copy-oriented naming to file-oriented naming, allowing skills to be staged into workspaces through links while preserving the shared workspace directories required by code execution and skill artifacts.
* Skill: Added cached filesystem skill repositories via `CachedFsSkillRepository` and `use_cached_repository=True` in `create_default_skill_repository()`, caching `SKILL.md` front matter and body by file signature to reduce repeated skill scanning and loading overhead while still invalidating entries when files change or are deleted.
* Code Execution: Extended workspace staging and runtime metadata to support link-mode staging, explicit workspace stage options, TTY flags, and `work/inputs` layout initialization so skill-provided files can be prepared before skill loading and code execution steps run.
* Examples/Docs: Added runnable examples and documentation for model retry, todo tools, task tools, shared HTTP client configuration, skill link staging, cached skill repositories, and tool usage updates across English and Chinese docs.

### Bug Fixes

* Model: Fixed loss of normal assistant text when a streaming OpenAI-compatible response contains both text and a tool call. The final non-partial response now keeps user-visible text while still converting parsed tool calls into structured `function_call` parts, preventing text that appeared in the stream from being dropped from session history and later model context.
* Model: Updated LiteLLM retry and error handling so normalized LiteLLM exception headers and status codes participate in the same retry decisions as OpenAI and Anthropic, and so failures after partial streaming output are surfaced as final errors instead of replayed.
* Skill: Ensured workspace layout creates `work/inputs` up front, avoiding races where code or skill commands attempt to copy input files before `skill_load` has linked or initialized the input directory.
* Telemetry: Updated model metrics reporting to align with the retry wrapper and renamed metric attributes so model calls report consistent retry-aware execution data.

## [1.1.10](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.10) (2026-06-18)

### Bug Fixes

* Model: fix error about pickle of OpenAIModel.


## [1.1.9](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.9) (2026-06-18)

### Features

* Model: Added `http_client_factory` support to `OpenAIModel`, allowing callers to inject a custom `httpx.AsyncClient` factory to control HTTP connection lifecycle and pool settings such as keepalive expiry (#83).

### Bug Fixes

* Telemetry: Switched `agent_run` and `invocation` spans back to `start_as_current_span` so child spans such as `call_llm` inherit the correct parent context, restoring complete trace attributes (including system instructions and tools) in Langfuse reporting.

## [1.1.8](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.8) (2026-06-12)

### Features

* Session: Reworked session history storage from `Event.model_flags`-based model visibility to an active/historical split, with `Session.events` holding the active model window and `Session.historical_events` optionally retaining events moved out by max-event filtering, TTL, or summarization.
* Session: Added `SessionServiceConfig.store_historical_events`, updated Redis, SQL, and InMemory persistence semantics for active/historical events, and kept list APIs lightweight by omitting both active and historical events from `list_sessions()`.
* Session: Optimized summarization by keeping `[summary_event, recent_events...]` as the new active window and checking only the leading summary anchor instead of repeatedly scanning the event list.
* Model: Added configuration support for OpenAI/Anthropic APIs and LiteLLM prompt cache.

### Bug Fixes

* Telemetry: Propagated span context correctly in async generators by using `start_span` with context attach/detach, and fixed member-agent input tracing to prefer `override_messages` over `user_content`.

## [1.1.7](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.7) (2026-06-05)

### Bug Fixes

* Runner: Added `close_session_service_on_close` and `close_memory_service_on_close` controls so short-lived runners can skip closing externally managed session and memory services, such as shared Redis-backed services.
* MCP: Updated Streamable HTTP session creation to prefer the non-deprecated `streamable_http_client` API, with fallback support for older MCP SDKs that only expose `streamablehttp_client`.
* MCP: Moved Streamable HTTP headers and timeout configuration onto an owned `httpx.AsyncClient`, avoiding deprecated transport arguments while keeping the HTTP client lifecycle tied to the MCP session context.
* Storage: Fixed frequent sqlite warnings in `SqlSessionService` by consistently using database-side `func.now()` for update timestamps.


## [1.1.6](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.6) (2026-06-03)

### Features

* Skill: Added a recoverable Cube sandbox runtime for skills, including `CubeClientConfig`, a unified `create_cube_sandbox_client` entry point, optional `auto_recover` support in `CubeSandboxClient`, sandbox lifecycle helpers, and direct `CubeWorkspaceRuntime` creation from the client.
* Skill: Unified skill load/run/exec/stager paths around repository-level workspace runtime resolution via `repository.get_workspace_runtime(ctx)`, so tools under the same skill repository share one workspace runtime context.
* MCP: Added MCP tool caching to avoid repeated network access.
* Tools: Added `GraphAgent` support in `AgentTool`, allowing wrapped graph agents to return results from tool context state.
* Examples/Eval: Restored evaluation examples that were previously removed during open-source cleanup.
* Optimizer: Added support for the prompt self-optimization `AgentOptimizer`.

### Bug Fixes

* Storage: Fixed frequent sqlite warnings in `SqlSessionService` by consistently using database-side `func.now()` for update timestamps.

## [1.1.5](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.5) (2026-05-19)

### Features

* Tools: Added `StreamingProgressTool` with matching `ToolsProcessor` plumbing so tools can surface intermediate progress as `partial=True` events while still emitting a single final `function_response`; included `BaseTool` streaming hooks, the `llmagent_with_streaming_progress_tool` example and verification script.
* Eval: Added `RemoteEvalService` to drive evaluations against agents exposed over remote interfaces, refactored `AgentEvaluator` to support remote agent calls, and expanded English/Chinese evaluation docs.
* Model: Landed the OpenAI-compatible adapter layer (`models/openai_adapter/{_base,_deepseek,_hunyuan}.py`) that isolates provider-specific behavior from `OpenAIModel`, including DeepSeek v4 thinking / `response_format` / `reasoning_content` / token usage handling and hy3-preview ToolPrompt text parsing with streaming filter.
* Examples: Added `examples/mempalace_mcp` (MemPalace via MCP) and updated `examples/llmagent_with_thinking` to enable `add_tools_to_prompt` only for hy3-preview and display thinking / tool calls / final answer separately.

* Utils: Added `json_loads_repair` and `json_repair_string` helpers (backed by `json_repair`) under `trpc_agent_sdk.utils`, with full unit test coverage.
* Model/Tools: Adopted `json_repair` only on JSON-tolerant paths — `JsonToolPrompt` / `XmlToolPrompt` parse_function, non-streaming OpenAI tool-call args, `AgentTool` structured-output validation, skills tool result parsing — while keeping strict `json.loads` for the streaming tool-call accumulator (to preserve "wait for next chunk" semantics) and Hunyuan plain-text `<arg_value>` parsing (to avoid silently coercing plain text into empty strings).
* Model: Fixed ToolPrompt streaming parsing so multiple tool calls in a single response are all preserved instead of only the last one being kept.

### Bug Fixes

* Teams: TeamAgent now honors `actions.skip_summarization` from custom tool events, so tools like `AgentTool(skip_summarization=True)` and `StreamingProgressTool(skip_summarization=True)` end the leader loop without an extra summarization turn (previously masked by leader's `disable_react_tool=True`).

## [1.1.4](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.4) (2026-05-13)

### Bug Fixes

* Tools: Removed default `mempalace_tool` exports from `trpc_agent_sdk.tools` to avoid forcing MemPalace optional dependencies during base package import.

## [1.1.3](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.3) (2026-05-12)

### Features

* Model: Added an OpenAI-compatible adapter layer to isolate provider-specific behaviors, including DeepSeek v4 reasoning/format handling and hy3-preview tool-prompt parsing support.
* Memory: Added MemPalace integration with `MemPalaceMemoryService` and `mempalace_tool`, plus related examples and documentation.
* Code Execution: Added Cube/E2B sandbox executor and workspace runtime with optional dependency support and end-to-end example coverage.
* Eval: Added support for evaluating the same metric across different LLMs.

### Bug Fixes

* Model: Fixed ToolPrompt streaming parsing so multiple tool calls in one response are preserved instead of only the last call.
* Storage: Improved SQL storage compatibility by filtering empty content parts, fixing MySQL `DynamicPickleType` serialization, and stabilizing session timestamp updates.
* Eval: Fixed judge-agent JSON output handling in the eval module.
* CI: Added missing `e2b-code-interpreter` test dependency to prevent cube test collection failures.

## [1.1.2.post1](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.2.post1) (2026-04-29)

### Features

* Session: Updated session summarization to retain full conversation history while marking summarized events as model-invisible.
* Session: Added backend-threaded summarization execution to avoid blocking front-end conversation turns.
* Skill: Added multi-user support for skill operations.

### Bug Fixes

* Code Execution: Fixed the conflict between code execution and tool invocation where tool data could be lost after code execution.
* MCP: Added support for parsing and returning multiple MCP tool results in a single response.

## [1.1.2](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.2) (2026-04-24)

### Features

* Telemetry: Added OpenTelemetry metrics reporting and introduced `custom_metrics` to support framework metric reporting when parsing remote agent responses.
* Tools: Added `web_search` with DuckDuckGo and Google providers, and added `web_fetch` for webpage content retrieval.
* Docs/Examples: Added usage documentation and examples for `web_search` and `web_fetch`.

### Bug Fixes

* Teams: Fixed parallel delegation signal loss and enabled streaming output in team delegation flows.

## [1.1.1](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.1) (2026-04-20)

### Features

* Storage: Added the `usage_metadata` field to SQL storage and introduced automatic migration for missing columns.
* Skill: Added cross-session skill state persistence so loaded skills can be reused across sessions, reducing repeated skill loading and unnecessary retry turns.
* Skill: Added skill install/uninstall awareness so the model can detect skill lifecycle changes and avoid missing-skill lookups or calls to uninstalled skills.
* Session: Added `usage_metadata` support in SQL session storage for persisting and reading token usage statistics.

### Bug Fixes

* Skill: Reduced hallucinated skill command generation when users intend to run commands, lowering invalid command attempts and retry loops.


## [1.1.0](https://github.com/trpc-group/trpc-agent-python/releases/tag/v1.1.0) (2026-04-07)

### Features

* Unified Agent framework with `LlmAgent`, `LangGraphAgent` and `TransferAgent`
* Multi-agent orchestration with built-in `Chain`, `Parallel`, and `Cycle` patterns, plus Team and nested Team collaboration
* Human-in-the-loop workflows with pause, review, and resume support for long-running tasks
* Rich tool ecosystem including built-in file/shell tools, MCP tools, LangChain tools, and extensible third-party integrations
* Extensible Skill system with local and HTTP distribution, dynamic loading, timeout control, and sandbox execution
* Code execution support with async runtime and sandbox/container execution options
* Session and memory services with in-memory, Redis, and SQL backends, including filtering, summarization, and scheduled cleanup
* RAG and knowledge capabilities through `LangchainKnowledge` with loaders, splitters, embedders, vector stores, retrievers, and prompt templates
* Evaluation framework with trajectory and response quality assessment, LLM-judge metrics, parallel evaluation, and JSON reporting
* Service and protocol integrations for A2A, AG-UI, and OpenClaw runtime scenarios
* OpenClaw runtime capabilities for gateway/chat/ui/deps workflows with pluggable channels, tools, skills, session and memory integration
* OpenClaw skill dependency management with profile-based inspection and install planning for common runtime environments
* Observability via tracing support, including end-to-end execution flow, tool-call traces, and cancellation traces
* Developer experience support with practical examples and DebugServer for local development and validation
