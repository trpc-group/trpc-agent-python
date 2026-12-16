# DSHAgent 自定义模型、API Key 和元数据示例

本示例演示 `DSHRunModel` 的每轮定制用法：`DSHConfig` 的模型目录里配置两个模型，`custom_dsh_input` 按用户选择本轮模型、写入该用户的 API key，并通过 `run_input.meta` 写入每轮元数据；profile 里的 DSH 插件从 `trpcRequestContext` 按 session id 读取这份元数据。Python 侧只把模型、key 和 meta 放进本轮 `session/trpc-prompt`；`trpc-jsonrpc-server` 在 `llm-pi-ai/request-headers` 里按协议构造 auth header，不会把 key 写进 DSH session。

## 关键特性

- **两个模型目录**：`DSHModelProvider.models` 配置两个模型，第一个通过 `DSHModel(default=True)` 作为默认模型，第二个作为可切换模型
- **每用户模型选择**：`custom_dsh_input` 按 `ctx.user_id` 读取 `TRPC_AGENT_<USER>_MODEL_NAME`（未设置时使用默认模型），写入 `run_input.model.model`
- **每用户 API key**：`custom_dsh_input` 按 `ctx.user_id` 读取 `TRPC_AGENT_<USER>_API_KEY`（未设置时回退到 `TRPC_AGENT_API_KEY`），写入 `run_input.model.api_key`
- **覆盖 route 静态凭据**：`DSHModelProvider.api_key` 故意配置成占位符 `unused`，请求能成功说明真正发出的是每轮 key，而不是 route 静态值
- **server 构造 auth header**：`trpc-jsonrpc-server` 保存 `sessionId -> {provider, api, apiKey}` 的私有 map，在 pi-ai 发起请求时按协议设置 `Authorization` / `x-api-key` / `x-goog-api-key`
- **key 不落会话**：`apiKey` 在 `agent.model.select()` 前被剥离，不进入 DSH session JSONL、`meta` 或 `trpcRequestContext`；示例在每轮结束后检查 session snapshot 不包含 key
- **profile 插件读取元数据**：`request-context-tool.mjs` 注册 `get_request_metadata` 工具，通过 `ctx.get('trpcRequestContext')?.get(sessionId)` 读取 `custom_dsh_input` 写入的 `user_id`、`invocation_id`
- **两个用户验证**：`alice` 使用 `glm53-flash`，`bob` 使用 `deepseek-v4-flash`；模型都调用 `get_request_metadata` 并返回各自的 `user_id`

## 执行流程

```text
custom_dsh_input(ctx, run_input)
  run_input.model.model = get_user_model(ctx.user_id)
  run_input.model.api_key = get_user_api_key(ctx.user_id)
  run_input.meta["user_id"] = ctx.user_id
  run_input.meta["invocation_id"] = ctx.invocation_id
        │
        ▼
session/trpc-prompt
  { sessionId, contentBlocks, meta, model: { provider, model, apiKey } }
        │
        ▼
trpc-jsonrpc-server
  ├─ _prepareModel(): 取出 apiKey，删除 model.apiKey
  ├─ perTurnApiKeys[sessionId] = { provider, api, apiKey }
  ├─ requestContext.set({ sessionId, meta })
  ├─ agent.model.select({ provider, model })       # 不带 apiKey
  └─ agent.followup(message)
        │
        ├─► llm-pi-ai 发起推理请求
        │     └─ llm-pi-ai/request-headers hook
        │          └─ headers.set('Authorization', 'Bearer <user key>')
        │
        ▼
gateway（收到用户 key，而不是 route 的 unused）
        │
        ▼
request-context-tool.mjs: get_request_metadata
  exec.agent.session.id → ctx.get('trpcRequestContext').get(sessionId).meta
        │
        ▼
返回 { sessionId, meta: { user_id, invocation_id } }
        │
  turn 结算 / dispose → 清理 perTurnApiKeys 和 trpcRequestContext
```

## Agent 层级结构说明

本例是单 Agent 示例，DSH 进程内部由 `trpc-jsonrpc-server` / `trpc-session-backend` / `trpc-request-context` 三个框架插件，以及 profile 里的 `request-context-tool` 工具插件协作：

```text
dsh_agent (DSHAgent)
├── DSHConfig
│   ├── profile: custom
│   ├── dsh_home: dsh-home
│   └── model: DSHModelProvider(provider=gateway, api=OPENAI_COMPLETIONS,
│              base_url=..., models=[glm53-flash(default), deepseek-v4-flash],
│              api_key="unused")
├── DSHRuntime
│   ├── trpc-jsonrpc-server      session/trpc-prompt + request-headers hook
│   ├── trpc-session-backend
│   └── trpc-request-context
├── custom_dsh_input
│   ├── run_input.model.model = 当前用户配置的模型
│   ├── run_input.model.api_key = 当前用户的 API key
│   └── run_input.meta = { user_id, invocation_id }
│
dsh-home/profiles/custom
└── plugins/request-context-tool.mjs
    └── get_request_metadata：从 trpcRequestContext 读取本轮 meta
```

关键文件：

- [examples/dsh_agent_with_custom/agent/config.py](./agent/config.py)：读取 gateway 配置和用户 API key，构造 `DSHConfig` / `DSHModelProvider` / `DSHModel`
- [examples/dsh_agent_with_custom/agent/agent.py](./agent/agent.py)：`custom_dsh_input` 按用户写入 `run_input.model.model`、`run_input.model.api_key` 和 `run_input.meta`
- [examples/dsh_agent_with_custom/dsh-home/profiles/custom/plugins/request-context-tool.mjs](./dsh-home/profiles/custom/plugins/request-context-tool.mjs)：`get_request_metadata` 工具，通过 `trpcRequestContext` 读取本轮元数据
- [examples/dsh_agent_with_custom/dsh-home/profiles/custom/cordis.patch.yml](./dsh-home/profiles/custom/cordis.patch.yml)：把 `request-context-tool` 插进 profile
- [examples/dsh_agent_with_custom/run_agent.py](./run_agent.py)：两个用户各跑一轮，校验工具调用、回答和 session snapshot
- [examples/dsh_agent_with_custom/.env.example](./.env.example)：环境变量模板

## 关键代码解释

### 1) 模型和 route 配置（`agent/config.py`）

- `DSHConfig.model` 配置一个 `openai-completions` 协议 route，`models` 里有两个 `DSHModel`：`TRPC_AGENT_MODEL_NAME`（默认模型，`default=True`）和 `TRPC_AGENT_SECOND_MODEL_NAME`（第二个模型）
- `DSHModelProvider.api_key` 设置为占位符 `unused`；框架会为它注入独立 env 并在 route 里写 `apiKeyEnv`。每轮请求的真实 key 通过 `DSHRunModel.api_key` 覆盖
- 用户模型读取顺序：`TRPC_AGENT_<USER_ID>_MODEL_NAME` 优先，未设置时使用默认模型
- 用户 key 读取顺序：`TRPC_AGENT_<USER_ID>_API_KEY` 优先，未设置时使用 `TRPC_AGENT_API_KEY`；`alice` 对应 `TRPC_AGENT_ALICE_API_KEY`，`bob` 对应 `TRPC_AGENT_BOB_API_KEY`

### 2) 每轮写入模型、API key 和元数据（`agent/agent.py`）

```python
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    if run_input.model is None:
        raise RuntimeError("DSHConfig.model must configure a default model for this example")
    run_input.model.model = get_user_model(ctx.user_id)
    run_input.model.api_key = get_user_api_key(ctx.user_id)
    run_input.meta["user_id"] = ctx.user_id
    run_input.meta["invocation_id"] = ctx.invocation_id
```

`run_input.model` 在 `DSHConfig.model` 有配置时由框架填好默认模型；回调更新本轮的 `model`、`api_key` 和 `meta`，不会改 `DSHConfig`，`_validate_model_selection()` 会校验选中的模型在配置目录里。`meta` 会原样作为 `session/trpc-prompt` 的 `meta` 发送，JS 插件通过 `trpcRequestContext` 读取，不会进入 DSH session JSONL。

### 3) 通过 trpcRequestContext 读取元数据（DSH 插件）

`cordis.patch.yml` 把 `request-context-tool.mjs` 作为本地插件插入 profile：

```yaml
- insert:
    - id: request-context-tool
      name: './plugins/request-context-tool.mjs'
```

插件声明 `inject = ['tools', 'trpcRequestContext']`，在工具的 `execute(args, exec)` 里用 `exec.agent.session.id` 取当前 session id，再从 `ctx.get('trpcRequestContext')?.get(sessionId)` 取出本轮 `{ sessionId, meta }`：

```js
const sessionId = String(exec.agent?.session.id ?? '')
const request = ctx.get('trpcRequestContext')?.get(sessionId)
if (request === undefined) {
  throw new Error(`missing trpcRequestContext for session ${sessionId}`)
}
return JSON.stringify({ sessionId: request.sessionId, meta: request.meta ?? {} })
```

`trpcRequestContext` 由框架插件 `trpc-request-context` 提供，`trpc-jsonrpc-server` 在 `agent.followup()` 前写入本轮 `{ sessionId, meta }`，run 结束时清理；同一个 DSH 进程里的多个 session 按 session id 隔离。示例中的 `get_request_metadata` 工具把读到的 `user_id` 和 `invocation_id` 返回给模型，`run_agent.py` 会断言工具被调用且返回内容包含当前 `user_id`。

### 4) 认证 header 构造（`trpc-jsonrpc-server`）

`trpc-jsonrpc-server` 从框架插件配置拿到 `providerApis`（route key → pi-ai 协议），支持以下映射：

| 协议 | Header |
|---|---|
| `openai-completions` | `Authorization: Bearer <key>` |
| `openai-responses` | `Authorization: Bearer <key>` |
| `anthropic-messages` | `x-api-key: <key>` |
| `google-generative-ai` | `x-goog-api-key: <key>` |

`apiKey` 只在 `session/trpc-prompt` 请求里传输，server 收到后立刻放进私有 `perTurnApiKeys` map，并从传给 `agent.model.select()` 的 model 对象中去掉；hook 只在 `request.sessionId` 和 `request.provider` 都匹配时才设置 auth header。`RunSession.dispose()` 会删除对应记录，请求失败和 server shutdown 也会清理。

provider 没有设置静态 `api_key` 时，框架会给 route 的 `apiKeyEnv` 注入非空占位值 `unused`；这样 DSH 解析凭据以及 pi-ai 的 `options.apiKey` 预检查都能通过，真实凭据由每轮 hook 写入的 auth header 覆盖。示例显式配置 `api_key="unused"`，是为了说明即使 route 上有静态占位值，每轮 key 也能覆盖它。

`DSHConfig.model=None` 的 profile-managed 模式没有 `providerApis` 元数据，带 `apiKey` 的请求会被拒绝；需要每轮 API key 时请使用 `DSHConfig.model` 配置 route。

### 5) 结果校验（`run_agent.py`）

每轮检查 `get_request_metadata` 工具被调用且返回值包含当前 `user_id`，最终回答包含 `user_id`；再从 `Session.state["_trpc_dsh_session"]` 取 DSH JSONL，断言其中不包含本轮 API key。

## 环境要求

- Python3.10+，推荐 Python3.12
- 项目根目录的 `venv` 已安装项目依赖和 DSH SDK：

```bash
python3 -c "from deepseek_harness import HarnessClient"
```

如果缺少 DSH SDK：

```bash
pip install "deepseek-harness-sdk>=0.2.1rc2"
```

或者直接安装 dsh extra：

```bash
pip install -e ".[dsh]"
```

## 运行步骤

### 配置环境变量

在 [examples/dsh_agent_with_custom/.env.example](./.env.example) 中参考配置，复制为 `.env` 后填写（或通过 `export`）：

- `TRPC_AGENT_API_KEY`
- `TRPC_AGENT_BASE_URL`
- `TRPC_AGENT_MODEL_NAME`
- `TRPC_AGENT_SECOND_MODEL_NAME`

如需给用户设置不同模型，再设置 `TRPC_AGENT_ALICE_MODEL_NAME`、`TRPC_AGENT_BOB_MODEL_NAME`；未设置时回退到 `TRPC_AGENT_MODEL_NAME`。如需给用户设置不同 key，再设置 `TRPC_AGENT_ALICE_API_KEY`、`TRPC_AGENT_BOB_API_KEY`；单独的 key 优先于 `TRPC_AGENT_API_KEY`。

### 运行命令

```bash
cd examples/dsh_agent_with_custom
python3 run_agent.py
```

## 运行结果（实测）

```text
===== user: alice =====
🆔 Session ID: 0f655b53...
🧠 Model: glm53-flash
🔑 API key source: TRPC_AGENT_ALICE_API_KEY or TRPC_AGENT_API_KEY

📝 User: Call get_request_metadata and reply with only the user_id from its metadata.
🤖 Assistant: 
🔧 [Tool Call: get_request_metadata({})]
📊 [Tool Result: {'result': '{"sessionId":"session:dsh_agent_custom_model_demo:alice:0f655b53-0395-48a8-aefe-9ad1f6a08dfb","meta":{"user_id":"alice","invocation_id":"e-c29067df-63ff-4ab9-96ff-c4e4bd023af1"}}'}]
alice
✅ user alice: answer='alice', metadata plugin verified, API key not in DSH session

===== user: bob =====
🆔 Session ID: eb79f8b7...
🧠 Model: deepseek-v4-flash
🔑 API key source: TRPC_AGENT_BOB_API_KEY or TRPC_AGENT_API_KEY

📝 User: Call get_request_metadata and reply with only the user_id from its metadata.
🤖 Assistant: 
🔧 [Tool Call: get_request_metadata({})]
📊 [Tool Result: {'result': '{"sessionId":"session:dsh_agent_custom_model_demo:bob:eb79f8b7-4cd7-4d03-9338-552c6b0c2384","meta":{"user_id":"bob","invocation_id":"e-b78e6ae5-66f7-4b2e-a6b2-3d61615134ca"}}'}]
bob
✅ user bob: answer='bob', metadata plugin verified, API key not in DSH session

custom model, API key, and request metadata verified
```

## 结果分析（是否符合要求）

结论：**符合本示例测试要求**。

- **每轮 key 生效**：route 静态 `api_key` 是占位符 `unused`，两个用户都得到回答，说明 `llm-pi-ai/request-headers` 注入的 `Authorization: Bearer <user key>` 覆盖了静态凭据
- **多模型切换生效**：`alice` 使用 `glm53-flash`，`bob` 使用 `deepseek-v4-flash`，两个模型都在 `DSHModelProvider.models` 目录里，`DSHConfig.model` 的默认模型是列表第一个
- **用户维度生效**：`custom_dsh_input` 按 `ctx.user_id` 查模型和 key，独立用户会话都能正常完成
- **元数据插件生效**：`get_request_metadata` 通过 `trpcRequestContext` 读到当前 session 的 `meta`，返回的 `user_id` 分别与 `alice`、`bob` 一致
- **key 不持久化**：`Session.state` 的 DSH JSONL 不包含 API key，`DSHRunModel` 的 `api_key` 也不出现在 `repr`
- **模型名可配置**：示例通过 `TRPC_AGENT_MODEL_NAME` / `TRPC_AGENT_SECOND_MODEL_NAME` 配置两个模型，验证时使用 `glm53-flash` 和 `deepseek-v4-flash`

## 适用场景建议

- 需要每个用户或每次调用使用独立模型和 API key：适合使用本示例
- 需要在 profile 插件里通过 `trpcRequestContext` 读取每轮业务元数据：适合使用本示例
- 需要了解 DSH 基础接入、工具调用和跨轮恢复：见 `examples/dsh_agent`
- 需要 DSH 工具执行期间插话（steering）：见 `examples/dsh_agent_with_steering`
- 需要验证 `LlmAgent` / `ClaudeAgent` / `LangGraphAgent` 的类似能力：见对应示例

**完整示例：** [examples/dsh_agent_with_custom](./)
