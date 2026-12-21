# DSHAgent：将 DeepSeek Harness 插件生态无缝引入 tRPC-Agent 服务

> 在业务场景中，DSH 作为一个 Node.js 运行时，难以直接接入到 tRPC 服务治理体系。为此，tRPC-Agent 通过支持 `DSHAgent`，封装了 DSH Python SDK 以驱动其 AgentRuntime，在复用 DSH 丰富的官方、社区及业务插件生态的同时，使其可以快速部署成 tRPC 服务。

## 1. 背景

DeepSeek Harness（简称 DSH）是 DeepSeek 开源的 Agent Harness（Agent 运行时），核心设计是 **everything-is-a-plugin**（基于 Cordis）：模型、工具、skill、sandbox、session 持久化、CLI/Web UI 都可以作为插件存在。

凭借强大的规划底座和丰富的官方/社区插件生态，DSH 获得了广泛关注，许多业务同学也积极尝试在自己的实际场景中引入并落地 DSH 应用。但在将其推进至生产部署并转化为线上多用户高并发服务的过程中，大家普遍反馈遇到了以下两个核心痛点：

- **生态复用成本高**：DSH 丰富的工具和插件均基于 Node.js 编写，如果直接使用标准的 Python 版 tRPC-Agent 提供服务，就必须将这套庞大的插件生态用 Python 重新实现一遍，不仅开发成本极高，也无法共享 DSH 社区后续持续迭代的生态红利。
- **服务化与多租户落地困难**：如果单独起一个 DSH 容器节点提供服务，又面临着需要自行解决子进程生命周期托管、多用户高并发会话映射与存储（如 Redis/MySQL 的打通）、流式事件适配、服务可观测性等一系列复杂的线上服务治理问题。

为了解决上述问题，tRPC-Agent 提供了 `DSHAgent`。它封装了 DSH Python SDK 以执行其 AgentRuntime，在保留 DSH 原生 Node.js 插件生态优势的同时，使其可以作为标准的 tRPC 接口快速部署成服务，复用已有的服务治理能力：

```text
直接部署 dsh：
  业务代码 ──► dsh CLI / Web ──► 插件
  （进程、会话、协议、多租户、服务治理都需要自己接）

通过 DSHAgent：
  业务代码 ──► tRPC-Agent 服务 ──► DSHAgent ──► dsh runtime ──► 插件
  （复用 tRPC 服务治理能力，保留 DSH 原生插件生态）
```
---

## 2. 架构设计

DSHAgent 将一次标准的 tRPC-Agent 调用转成一轮 DSH Run，并通过插入一些DSH插件实现流式输出与会话管理。

### 2.1 DSHAgent整体架构

如下架构所示，DSHAgent 主要负责如下工作：
- **DSH Runtime 生命周期管理**：通过调用 init/destroy 拉起/停止子进程
- **DSH Runtime 协议转换**：
  - tRPC-Agent -> DSH Runtime：通过扩展官方 SDK 的协议到 trpc-jsonrpc-server 支持流式、cancel、steer运行时插话等能力，通过新增一个 trpc-request-context 插件，允许在每次 Agent 运行时，携带一些用户自定义信息（比如用户自己实现里一个插件，需要从http请求里获取某些业务场景相关的信息，可以使用这个能力）
  - DSH Runtime -> tRPC-Agent：将 Runtime 返回的内容转成标准的 tRPC-Agent Event，从而可以直接接入到已有的 tRPC 服务中（AGUI/A2A等）
- **DSH Runtime 会话管理**：通过注入 trpc-session-backend 的 DSH 插件，打通框架的 SessionService，从而可以复用已有的 Session生态组件（Redis/Mysql等），如果用户希望自己提供这类 Session 存储 DSH 插件，可以通过 custom_persistent=True，关掉 trpc 相关 DSH 插件的注入；
- **DSH Runtime 集成用户定制插件**：支持用户在 DSH Profile（如 cordis.patch.yml 和 plugins 目录）中定制业务私有插件（如私有工具、审计日志、安全拦截器等），并通过 DSHAgent 的 custom_dsh_input 动态传入上下文，实现业务插件、社区生态与框架原生插件的按需混用与分层扩展；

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
|   - DSH Runtime进程生命周期管理 (init() / destroy())                 |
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
|  |  - session/trpc-cancel (取消当前 turn)                       |  |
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

### 2.2 DSHAgent处理时序

以一次与 DSHAgent 的会话为例，Python 侧的 DSHAgent 会先从 SessionService 中读取历史会话 JSONL 快照并与用户 Prompt 一起发送给 JS 侧的 DSHProcess；DSHRuntime 接收并恢复会话后开始执行请求，并将生成的 Token（assistant.delta）及工具调用事件实时流式回传；执行结束后，DSHAgent 将会获取最新会话快照并写回 SessionService，从而完成会话状态的持久化，以支持跨节点调用。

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
python3.12 -m venv venv
source venv/bin/activate
pip install "trpc-agent-py[dsh]"
```

安装完成后，验证 `dsh` 命令行工具是否可用：
```bash
export DSH_HOME="./dsh-home"
dsh --version
```

### 3.2 初始化 Profile

使用 `dsh` CLI 命令在指定目录下生成一个 Profile。后续的 Node.js 插件和 cordis 配置都会放在此目录下。
```bash
# Profile将会生成到 DSH_HOME 指定的目录下面，所以执行CLI必须要设置这个环境变量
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
import uuid
from pathlib import Path
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content, Part
from trpc_agent_sdk.plugins.dsh import DSHAgent, DSHConfig, DSHModelProvider, DSHProviderAPI, DSHModel, DSHRunInput
from trpc_agent_sdk.context import InvocationContext

# 定义每轮多用户工作区隔离的回调
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    # 注意到，DSH启动时候，默认使用的是本地目录作为各用户的执行环境，必须要保证对应路径存在，因此需要通过回调提前创建好路径
    # 如果使用远程沙箱（CubeSandbox），可以根据业务自身需要来指定沙箱中的cwd路径，关于沙箱示例，见下面更多用法（这个例子我们暂时不加，我们先把已有的内容写好）
    cwd = Path("dsh-workspace") / ctx.user_id
    cwd.mkdir(parents=True, exist_ok=True)
    run_input.cwd = str(cwd.resolve())

async def main():
    # 配置底座启动参数和模型路由（请替换为实际可用的 base_url、模型名和 api_key）
    config = DSHConfig(
        dsh_home="dsh-home",
        profile="my-agent",
        model=DSHModelProvider(
            provider="openai",
            api=DSHProviderAPI.OPENAI_COMPLETIONS,
            base_url="https://api.openai.com/v1",
            models=[DSHModel(id="gpt-4o")],
            api_key="your-api-key"
        )
    )

    agent = DSHAgent(
        name="my_dsh_agent",
        dsh_conf=config,
        custom_dsh_input=custom_dsh_input
    )

    # 1. 初始化 DSH Runtime 子进程，只需要进程启动时，执行一次即可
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
                    if part.text and not part.thought:
                        print(part.text, end="", flush=True)
            else:
                for part in event.content.parts:
                    if part.function_call:
                        print(f"\n🔧 [调用工具]: {part.function_call.name}")
                    elif part.function_response:
                        print(f"📊 [工具结果]: {part.function_response.response}")
        print()
    finally:
        # 3. 清理 DSH Runtime 子进程资源
        await agent.destroy()

if __name__ == "__main__":
    asyncio.run(main())
```

完整示例见：[examples/dsh_agent](../../../examples/dsh_agent)

---

## 4. 更多用法

### 4.1 自定义业务 DSH 插件

DSH 核心采用 Cordis 插件架构，用户可以通过直接在 Profile 中编写和配置自定义 JS/MJS 插件，轻松地为 Agent 扩展工具（Tools）或定制 Skill。

以下是为 Agent 新增一个自定义“天气查询”工具的完整步骤：

```text
文件目录结构变更：
dsh-home/profiles/my-agent/
├── plugins/
│   └── weather-tool.mjs           # 新增：编写工具的具体注册和执行逻辑
└── cordis.patch.yml               # 修改：声明加载自定义插件
```

**1. 新增工具插件**

在上面创建的 Profile 目录（如 `dsh-home/profiles/my-agent/`）下创建 `plugins/weather-tool.mjs`：

```javascript
import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'weather-tool'
export const inject = ['tools']

const WEATHER_DATA = {
  Beijing: { city: 'Beijing', temperature: '25°C', condition: 'Sunny' },
  Shanghai: { city: 'Shanghai', temperature: '20°C', condition: 'Cloudy' },
}

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'get_weather_report',
    description: 'Get the current weather report for one city.',
    parameters: {
      city: {
        type: 'string',
        required: true,
        description: 'City name, for example Beijing or Shanghai.',
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          city: { type: 'string', required: true },
          temperature: { type: 'string', required: true },
          condition: { type: 'string', required: true },
        },
      },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args) {
      return WEATHER_DATA[args.city] ?? {
        city: args.city,
        temperature: 'Unknown',
        condition: 'Unknown',
      }
    },
  }))
}
```

**2. 配置插件**

在同级 Profile 目录下的 `cordis.patch.yml`（或 `cordis.yml`）中添加如下声明，以便 DSH 启动时自动加载该本地插件：

```yaml
- insert:
    - id: weather-tool
      name: './plugins/weather-tool.mjs'
```

执行 Agent，即可观测到日志里 `get_weather_report` 工具的调用。

完整示例见：[examples/dsh_agent](../../../examples/dsh_agent)

### 4.2 自定义业务元数据

Python 侧在执行时，允许向 DSH 进程传递自定义业务元数据（如租户信息、追踪 TraceId 等）。DSH 端通过内置的 `trpc-request-context` 插件，在运行期间基于 `sessionId` 隔离保存此上下文，供自定义 JS 插件消费以处理定制鉴权、行为审计或日志过滤。

**1. Python 侧传递元数据**

通过 `runner.run_async` 的 `RunConfig.custom_data` 传入，DSHAgent 会自动将其放入本轮 `run_input.meta` 并透传给 DSH：

```python
from trpc_agent_sdk.configs import RunConfig

async for event in runner.run_async(
    user_id=user_id,
    session_id=session_id,
    new_message=Content(parts=[Part(text="请查询北京天气")]),
    run_config=RunConfig(custom_data={"tenant": '{"tenant_id": "tenant-a"}'}),
):
    ...
```

如果需要在每轮请求时动态修改元数据，可以通过 `custom_dsh_input` 回调补充或覆盖 `run_input.meta`：

```python
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    # 回调中可以直接修改本轮 meta
    # 可以通过 ctx.run_config.custom_data 读取传入的 custom_data
    run_input.meta["tenant"] = '{"tenant_id": "tenant-a"}'
```

**2. DSH 侧 JS 插件通过 `trpcRequestContext` 获取业务本轮元数据**
创建 `plugins/tenant-policy.js`：
```javascript
export const name = 'tenant-policy'
export const inject = ['tools', 'trpcRequestContext']

export function apply(ctx) {
  ctx.on('tools/pre-execute', (exec) => {
    const sessionId = String(exec.agent?.session.id ?? '')
    // 从注入的上下文存储中，通过 sessionId 获取本轮传入的元数据
    const request = ctx.get('trpcRequestContext')?.get(sessionId)
    const tenant = JSON.parse(request?.meta?.tenant ?? '{}')

    if (tenant.tenant_id !== 'tenant-a') {
      return { kind: 'deny', reason: 'tenant mismatch' }
    }
    return { kind: 'allow' }
  })
}
```

配置好本地插件（配置步骤参见 4.1）之后即可实现按每轮请求携带的安全上下文进行拦截。

完整示例见：[examples/dsh_agent_with_custom](../../../examples/dsh_agent_with_custom)

### 4.3 动态模型路由

在多租户等业务场景中，通常需要按每轮请求动态切换底层模型，或根据当前用户路由不同的 API Key 进行独立计费。通过在 `custom_dsh_input` 回调中动态修改 `run_input.model` 参数，即可实现模型和凭据的动态切换：

```python
async def custom_dsh_input(ctx: InvocationContext, run_input: DSHRunInput) -> None:
    # 框架默认初始化了 DSHConfig 中默认模型的路由配置，可以在此按用户或请求改写底层路由
    if run_input.model is not None:
        # 动态指定本轮调用的底层模型
        run_input.model.model = "deepseek-reasoner" if ctx.user_id == "admin" else "deepseek-chat"
        # 覆盖本轮调用的专属 API Key
        run_input.model.api_key = "sk-user-specific-key-xxx"
```

本回调中设置的 `api_key` 仅作为一次性握手凭证在子进程内部鉴权，**绝对不会**被写入 DSH 的 Session 历史快照（JSONL 文本）中，以此确保多租户会话持久化时的凭证安全。

完整示例见：[examples/dsh_agent_with_custom](../../../examples/dsh_agent_with_custom)

### 4.4 Cancel取消

DSHAgent 支持在流式输出中、工具调用中、工具调用后，这些阶段的取消正在执行的 Agent，统一通过下面的方式进行取消：

```python
# 示例：在长文本流式生成或耗时工具执行时，通过 Runner 触发取消
await runner.cancel_run_async(
    user_id=user_id,
    session_id=session_id,
)
```

取消之后，再继续对话，取消之前的状态（流式输出内容、工具状态）仍然保留在会话里，用户可基于这些被状态进一步指导Agent的工作。

完整示例见：[examples/dsh_agent_with_cancel](../../../examples/dsh_agent_with_cancel)

### 4.5 Steering插话

DSHAgent 支持在流式输出中、工具调用中、工具调用后，这些阶段向正在执行的 Agent 注入插话信息进行纠偏或补充，统一通过下面的方式进行插话：

```python
# 示例：在慢工具执行过程中，启动另一个 Runner 向同一会话发送插话指令进行纠偏
steering_runner = Runner(app_name="dsh_demo", agent=agent, session_service=session_service)

# 纠正之前的查询需求
await steering_runner.send_steering(
    user_id=user_id,
    session_id=session_id,
    content=Content(role="user", parts=[Part.from_text(text="改查上海的天气，请使用天气工具重新查询。")])
)
```

插话之后，Agent 将在当前 step 结束前收到插话信息（例如在当前批次工具执行结束后），模型将结合当前的工具执行结果和新的插话输入重新规划下一步动作。

完整示例见：[examples/dsh_agent_with_steering](../../../examples/dsh_agent_with_steering)

### 4.6 自定义Callbacks

DSHAgent 支持在流式输出中、工具调用中、工具调用后，这些阶段通过回调函数（Callbacks）感知Agent的执行情况，统一通过下面的方式进行注册：

```python
from typing import Any
from trpc_agent_sdk.context import InvocationContext
from trpc_agent_sdk.models import LlmRequest, LlmResponse
from trpc_agent_sdk.tools import BaseTool

# 定义大模型及工具调用前后的只读回调函数
def before_model_callback(ctx: InvocationContext, llm_request: LlmRequest) -> None:
    # 模型调用开始前触发
    print("模型调用开始")

async def after_model_callback(ctx: InvocationContext, llm_response: LlmResponse) -> None:
    # 模型调用结束后触发，可以读取生成的文本或 token 消耗
    print(f"模型调用结束，生成文本: {llm_response.get_text()}")

def before_tool_callback(ctx: InvocationContext, tool: BaseTool, args: dict[str, Any], response: Any) -> None:
    # 工具调用开始前触发
    print(f"准备调用工具: {tool.name}，参数: {args}")

def after_tool_callback(ctx: InvocationContext, tool: BaseTool, args: dict[str, Any], response: Any) -> None:
    # 工具取得结果后触发
    print(f"工具 {tool.name} 调用结束，结果: {response}")

# 注册回调
agent = DSHAgent(
    name="my_dsh_agent",
    dsh_conf=config,
    before_model_callback=before_model_callback,
    after_model_callback=after_model_callback,
    before_tool_callback=before_tool_callback,
    after_tool_callback=after_tool_callback,
)
```

回调注册后，在 Agent 执行过程中会自动触发这些回调以读取对应的执行状态和入参。需要注意的是，由于 DSH 运行在独立的 Node.js 子进程中，这些回调属于跨进程的**受限只读回调**：
- **只读观察**：回调仅供读取执行状态或输入输出参数，其返回值会被忽略，不支持通过修改参数或返回值来干预或改变 JS 侧底座 Runtime 的实际执行。
- **异步解耦**：这些回调是在 Python 侧接收到子进程事件通知帧时异步触发的（非执行前拦截器）。如需要阻断工具执行、劫持模型请求或干预执行流，应当使用 `custom_dsh_input`、DSH 插件或自定义 JS 插件。

完整示例见：[examples/dsh_agent_with_callbacks](../../../examples/dsh_agent_with_callbacks)

### 4.7 自定义会话存储插件

默认情况下（`custom_persistent=False`），框架会将 DSH 的 JSONL 快照存储在 tRPC-Agent 的单个 Session 的 `state["_trpc_dsh_session"]` 中，从而复用 tRPC-Agent 已有的 Session 存储组件。

如果你希望使用业务定制的 DSH Session 存储组件，可以通过下面的方式，禁掉框架的Session存取行为，改由自己实现 DSH 的会话插件：

```python
agent = DSHAgent(
    name="my_dsh_agent",
    dsh_conf=config,
    custom_persistent=True,  # 使用用户 DSH 存储插件
)
```
