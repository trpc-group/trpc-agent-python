# DSHAgent：将 DeepSeek Harness 插件生态无缝引入 tRPC-Agent 服务

DeepSeek Harness（简称 DSH）是 DeepSeek 开源的 Agent Harness（Agent 运行时），核心设计是 **everything-is-a-plugin**（基于 Cordis）：模型、工具、skill、sandbox、session 持久化、CLI/Web UI 都可以作为插件存在。

在业务场景中，DSH 作为一个 Node.js 运行时，难以直接接入到 tRPC 服务治理体系。为此，tRPC-Agent 通过支持 `DSHAgent`，封装了 DSH Python SDK 以驱动其 AgentRuntime，在复用 DSH 丰富的官方、社区及业务插件生态的同时，使其可以快速部署成 tRPC 服务。

## 1. 背景

以 DSH、Hermes 为代表的优秀 Agent 运行时，在服务部署时面临以下痛点：
- **底座重复建设**：如果重头用 Python 实现 Agent loop、工具调用、沙箱隔离、多用户 Session 管理，需要极大的维护成本。
- **生态隔离**：DSH 社区已经积累的大量优秀的官方/社区/私有 Node.js 插件与 Skill 无法直接被 tRPC 服务所复用。
- **服务化难题**：单独将 DSH 作为 Node 服务部署，需要开发者自行解决进程生命周期管理、会话映射、多用户隔离、事件流适配、可观测性埋点等问题。

**DSHAgent** 的引入完美地解决了这些问题。对业务开发者来说，它提供标准的 `BaseAgent` 接口，参与 tRPC-Agent 的统一编排与会话治理；对 DSH 侧来说，它原汁原味地保留了 Node.js 的插件机制、profile 配置和 session 历史。

```text
直接部署 dsh：
  业务代码 ──► dsh CLI / Web ──► 插件
  （进程、会话、协议、多租户、服务治理都需要自己接）

通过 DSHAgent：
  业务代码 ──► tRPC-Agent 服务 ──► DSHAgent ──► dsh runtime ──► 插件
  （复用 tRPC 服务治理能力，保留 DSH 原生插件生态）
```

适合采用 DSHAgent 的场景：
1. 已经沉淀了 DSH 插件或 Skill，想要零成本部署成 tRPC 服务的场景。
2. 已经在用 tRPC-Agent，想直接复用 DSH 的优秀 Agent 规划能力、工具、沙箱等，不想单独配置维护另一套 Node 服务。
3. 新业务想组合使用 tRPC-Agent（做上层会话和编排）与 DSH（做单体运行底座）。

---

## 2. 架构设计

DSHAgent 将一次标准的 tRPC Invocation 转成一轮 DSH run，并通过适配插件实现流式输出与通知流的回传。

### 2.1 整体架构

```text
+-------------------------------------------------------------------+
|                        tRPC-Agent Runner                          |
|                                                                   |
|         run_async() / tRPC Event (streaming response, etc.)       |
+----------------─────────────────┬─────────────────────────────────+
                                  │
                                  ▼
+-------------------------------------------------------------------+
|                            DSHAgent                               |
|                                                                   |
|   - 进程生命周期管理 (init() / destroy())                          |
|   - 协议转换 (DSH Frame -> tRPC Event)                            |
|   - 状态隔离与 custom_persistent 存储选择                             |
+----------------─────────────────┬─────────────────────────────────+
                                  │
                   stdio JSON-RPC │ (trpc-prompt / trpc-jsonl)
                                  ▼
+-------------------------------------------------------------------+
|                   DSH Runtime (Node.js Process)                   |
|                                                                   |
|  +-------------------------------------------------------------+  |
|  |                    trpc-jsonrpc-server                      |  |
|  |                                                             |  |
|  |  - session/trpc-prompt (首轮 create / 后续 resume)          |  |
|  |  - session/trpc-cancel (打断当前 turn)                       |  |
|  |  - session/trpc-steer  (注入插话 message)                    |  |
|  |  - session/trpc-jsonl  (获取会话快照)                        |  |
|  +-------------------------------------------------------------+  |
|  +-------------------------------------------------------------+  |
|  |                   trpc-session-backend                      |  |
|  |                                                             |  |
|  |  - custom_persistent=False 时，负责从 jsonl 构建/导出 session|  |
|  +-------------------------------------------------------------+  |
|  +-------------------------------------------------------------+  |
|  |                   trpc-request-context                      |  |
|  |                                                             |  |
|  |  - 将 meta (tenant_id / trace_id) 隔离传递给 JS 业务插件     |  |
|  +-------------------------------------------------------------+  |
|  +-------------------------------------------------------------+  |
|  |                      DSH AgentLoop & Plugins                |  |
|  |                                                             |  |
|  |  - model provider / tool / skill / terminal / sandbox       |  |
|  +-------------------------------------------------------------+  |
+-------------------------------------------------------------------+
```

### 2.2 核心组件描述

- **DSHAgent (Python 侧)**：
  对上承接 Runner 的驱动，对下管理 `DSHRuntime` 的生命周期。通过 `_EventConverter` 将 DSH 生成的流式 delta 帧、工具调用事件等，归一化地转换为标准 tRPC-Agent Event。
- **trpc-jsonrpc-server (JS 侧插件)**：
  框架内置注入的 DSH 插件。通过 stdio 承接 Python 侧的请求，重写 `initialize`。支持多 session 并发；额外订阅 `agent/assistant-stream`，转化为 `session.assistant.delta` 流式通知回传给 Python 侧。
- **trpc-session-backend (JS 侧插件)**：
  会话快照支持插件。在 `custom_persistent=False`（框架托管）模式下，负责按每轮请求携带的 `jsonl` 恢复会话，并在会话结束时导出并同步最终的 JSONL 快照。
- **trpc-request-context (JS 侧插件)**：
  隔离上下文插件。用于在多用户并发请求时，把请求维度的元数据（如 `tenant_id`、`trace_id` 等）安全存储在 side store 中。其他业务 JS 插件可以通过 `ctx.get('trpcRequestContext')` 极具针对性地读取这些参数进行安全审计或鉴权。

### 2.3 会话请求时序图

```text
 Runner (Python)        DSHAgent (Python)       SessionService (Python)      DSHProcess (JS)
   │                           │                         │                          │
   │ run_async(ctx)            │                         │                          │
   ├──────────────────────────►│                         │                          │
   │                           │ read Session.state      │                          │
   │                           ├────────────────────────►│  (jsonl string or "")    │
   │                           │                         │                          │
   │                           │ session/trpc-prompt     │                          │
   │                           │ { sessionId,            │                          │
   │                           │   contentBlocks,        │                          │
   │                           │   jsonl, cwd,           │                          │
   │                           │   meta, model? }        │                          │
   │                           ├─────────────────────────┼─────────────────────────►│
   │                           │                         │                          ├── jsonl == ""?
   │                           │                         │                          │   ├─ create
   │                           │                         │                          │   └─ resume
   │                           │                         │                          ├── followup(input)
   │                           │◄── receipt {messageId} ─┼──────────────────────────┤
   │                           │◄── assistant.delta ─────┼──────────────────────────┤ stream chunk
   │◄── Event (partial) ───────┤                         │                          │
   │                           │◄── session.event(tool) ─┼──────────────────────────┤ tool call/result
   │◄── Event (full) ──────────┤                         │                          │
   │                           │◄── status(idle) ────────┼──────────────────────────┤ finished
   │                           │                         │                          │
   │                           │ session/trpc-jsonl      │                          │
   │                           ├─────────────────────────┼─────────────────────────►│ (Only if custom_persistent=False)
   │                           │◄── {jsonl} ─────────────┼──────────────────────────┤
   │                           │ write_state_delta       │                          │
   │                           │ { jsonl }               │                          │
   │                           ├────────────────────────►│                          │
   │                           │                         │                          │
   │◄── final response ────────┤                         │                          │
   │                           │                         │                          │
```

---

## 3. 快速上手

### 3.1 环境准备

安装带 `dsh` 可选依赖的 `trpc-agent-py`。此操作会自动带上 DSH 官方 Python SDK。
```bash
pip install "trpc-agent-py[dsh]"
```
安装完成后，验证 `dsh` 命令行工具是否可用：
```bash
dsh --version
```

### 3.2 初始化 Profile

使用 `dsh` CLI 命令在指定目录下生成一个 Profile。后续的 Node.js 插件和 cordis 配置都会放在此目录下。
```bash
export DSH_HOME="./dsh-home"

dsh --profile my-agent \
  --from-default-profile sdk \
  --dump-default-config >/dev/null
```
生成的目录结构如下：
```text
./dsh-home/
├── profiles/
│   └── my-agent/                  # 我们的 DSH profile 目录
│       ├── package.json           # DSH bundle 依赖
│       ├── cordis.yml             # 基础插件组合
│       └── cordis.patch.yml       # 业务自填的 patch 插件配置
├── attachments/                   # 图片或文件附件临时目录（自动生成）
└── storages/                      # DSH 派生缓存（自动生成）
```
建议在 `.gitignore` 中忽略整个 `dsh-home` 目录，仅备份、提交你自定义的 JS 插件和 yaml 补丁。

### 3.3 基础接入示例

创建 `quickstart.py`：

```python
import asyncio
import os
import uuid
from pathlib import Path
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content, Part
from trpc_agent_sdk.plugins.dsh import DSHAgent, DSHConfig, DSHModelProvider, DSHProviderAPI, DSHModel, DSHRunInput
from trpc_agent_sdk.context import InvocationContext

# 定义每轮多用户工作区隔离的回调
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    # 隔离多租户的沙箱工作目录
    cwd = Path("dsh-workspace") / ctx.user_id
    cwd.mkdir(parents=True, exist_ok=True)
    run_input.cwd = str(cwd.resolve())

async def main():
    # 配置底座启动参数和网关模型路由
    config = DSHConfig(
        dsh_home="dsh-home",
        profile="my-agent",
        model=DSHModelProvider(
            provider="openai",
            api=DSHProviderAPI.OPENAI_COMPLETIONS,
            base_url=os.getenv("TRPC_AGENT_BASE_URL", "https://api.openai.com/v1"),
            models=[DSHModel(id=os.getenv("TRPC_AGENT_MODEL_NAME", "gpt-4o"))],
            api_key=os.getenv("TRPC_AGENT_API_KEY", "your-api-key")
        )
    )

    agent = DSHAgent(
        name="my_dsh_agent",
        dsh_conf=config,
        custom_dsh_input=custom_dsh_input
    )

    # 1. 初始化底座（仅在应用启动时拉起，不要在每轮请求中重复调用）
    await agent.init()

    try:
        runner = Runner(
            app_name="dsh_demo",
            agent=agent,
            session_service=InMemorySessionService()
        )

        user_id = "alice"
        session_id = str(uuid.uuid4())

        # 2. 执行单轮任务
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=Content(parts=[Part(text="请在当前目录下创建 test.txt，写入：'DSH is cool!'。完成之后只回复 done。")])
        ):
            if event.partial:
                for part in event.content.parts:
                    if part.text:
                        print(part.text, end="", flush=True)
            else:
                for part in event.content.parts:
                    if part.function_call:
                        print(f"\n🔧 [调用工具]: {part.function_call.name}")
                    elif part.function_response:
                        print(f"📊 [工具结果]: {part.function_response.response}")
        print()
    finally:
        # 3. 回收子进程（应用退出前调用）
        await agent.destroy()

if __name__ == "__main__":
    asyncio.run(main())
```

---

## 4. 更多用法

### 4.1 动态模型与每轮凭证路由 (Per-turn Model & API Key Route)

在多租户 SaaS 部署场景中，通常每个用户需要指定不同的模型或使用自己的 API Key 计费。你可以通过 `custom_dsh_input` 动态控制：

```python
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    if run_input.model is not None:
        # 根据用户动态切换底层模型
        run_input.model.model = "deepseek-reasoner" if ctx.user_id == "admin" else "deepseek-chat"
        # 传递用户级别的专有 API Key
        run_input.model.api_key = "sk-user-specific-key-xxx"
```
`apiKey` 只在 `session/trpc-prompt` 请求中安全传输，在 DSH 服务端通过 `trpc-jsonrpc-server` 生成最终推理 HTTP 头的 authorization 字段，**绝对不会**被写入 DSH 的 Session 历史 JSONL 中，防止凭证泄露。

### 4.2 自管持久化模式 (custom_persistent=True)

默认情况下（`custom_persistent=False`），框架会将 DSH 的 JSONL 快照存储在 `Session.state["_trpc_dsh_session"]` 中。如果你希望将会话快照直接交由 DSH Profile 中的存储插件（例如写入本地磁盘、MySQL、Redis 或对象存储）来接管：

```python
agent = DSHAgent(
    name="my_dsh_agent",
    dsh_conf=config,
    custom_persistent=True,  # 开启用户自管模式
)
```
- **开启后**：tRPC-Agent 侧将不再读取和写入 `Session.state`，Prompt 不带 `jsonl` 字符串，且轮末不再调用 `session/trpc-jsonl`。DSH 会话的持久化完全交由用户 Profile 内配置的 `SessionPersistence` JS 插件进行读写。

### 4.3 元数据传递与 DSH 插件交互 (Metadata Exchange with DSH Plugins)

Python 侧可以将业务元数据序列化后放入 `meta` 中，供 DSH 自定义 JS 插件在 Hook 拦截器中进行鉴权、过滤和审计：

**Python 侧传递元数据**：
```python
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    # 传递结构化元数据
    run_input.meta["tenant"] = '{"tenant_id": "tenant-a", "role": "developer"}'
```

**DSH 侧 JS 插件消费元数据 (`$DSH_HOME/profiles/my-agent/plugins/tenant-policy.js`)**：
```js
export const name = 'tenant-policy'
export const inject = ['tools', 'trpcRequestContext']

export function apply(ctx) {
  ctx.on('tools/pre-execute', (exec) => {
    const sessionId = String(exec.agent?.session.id ?? '')
    
    // 按 sessionId 从 request context 中取出本轮 meta
    const meta = ctx.get('trpcRequestContext')?.get(sessionId)?.meta
    const tenant = JSON.parse(meta?.tenant ?? '{}')

    // 鉴权逻辑
    if (tenant.tenant_id !== 'tenant-a') {
      return { kind: 'deny', reason: 'tenant mismatch' }
    }
    return { kind: 'allow' }
  })
}
```

### 4.4 取消与插话 (Cancel & Steering)

DSHAgent 原生支持 `Runner.cancel_run_async()` 和 `Runner.send_steering()`，行为机制如下：

- **Cancel（打断）**：
  Python 侧在 `Frame` 循环中进行协作式轮询。一旦检测到 Runner 触发了取消信号，会向 DSH 发送 `session/trpc-cancel` 信号。DSH 会打断正在运行的 LLM 生成或正在执行的 Sandbox 命令行。被终止的步骤会以 `interrupted: true` 格式落盘，保证下一轮 resume 恢复时，模型能够获知前一轮在何处被打断，状态完全一致。
- **Steering（插话）**：
  在 Agent 运行中调用 `send_steering()` 会将补充要求放入队列，并在下一个 step 开始前作为 `user/message` 塞给模型（插话通常在工具执行时极为有效，模型可根据工具结果与插话一并调整下步计划）。

### 4.5 遥测与可观测性 (Telemetry & Observability)

DSHAgent 重用了 tRPC-Agent 已有的 Telemetry 机制：
- DSH 发送的 `assistant/message` 被 `_EventConverter` 转译为带 `usage_metadata` 归一化字段的 tRPC Event。
- 所有的 Token 统计（Prompt/Completion/Cache Tokens）均会自动喂给 `CustomMetricsReporter`，产生标准的 `gen_ai.*` 指标度量。
- DSH 触发的 `tool/call` 和 `tool/result` 会被转换为工具调用 Event，驱动 OpenTelemetry 追踪产生完美的 `execute_tool` Span，无缝对齐普通的 Python Agent 观测。
