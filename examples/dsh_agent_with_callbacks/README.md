# DSHAgent Model 与 Tool 回调示例

本示例演示 `DSHAgent` 的 model / tool 回调能力：复用框架已经在 `trpc_agent_sdk/agents/_callback.py` 定义好的 `ModelCallback`、`ToolCallback`，不新增 callback 类型；`DSHAgent` 直接围绕 `event = converter.convert(frame)` 的转换结果触发回调，每轮 run 创建一个 `_CallbackInvoker` 保存本轮状态并调用回调，不再单独维护按 raw frame 分发的回调层。示例给 `DSHAgent` 同时注册 `before_model_callback`、`after_model_callback`、`before_tool_callback` 和 `after_tool_callback`，运行一轮会调用 `get_weather_report` 工具的对话，并校验回调顺序、参数对象和最终回答。

## 关键特性

- **复用现有 callback 定义**：`DSHAgent` 的四个字段直接使用 `ModelCallback` 和 `ToolCallback`；`before_agent_callback` / `after_agent_callback` 仍然由 `BaseAgent` 的 `AgentCallbackFilter` 提供
- **Event 回调**：回调基于 DSH 已经发给 Python 的 `session.event` 触发，不改 `trpc-jsonrpc-server.mjs`、`DshClient` 和 JSON-RPC 协议
- **before_model 只触发一次**：本轮第一个转换出 Event 的 DSH frame 触发一次（不是模型请求发出前），传入空 `LlmRequest()`，不做字段映射
- **其余回调跟着转换后的 Event 走**：`assistant/message` Event 触发 `after_model_callback` 和 `before_tool_callback`，`tool/result` Event 触发 `after_tool_callback`；流式 delta 不触发任何回调
- **一次模型响应触发一次 after_model**：只在完整 `assistant/message` 转出的 Event 到达时触发一次，直接传入该 Event（`Event` 继承自 `LlmResponse`）
- **tool result 尽量补齐信息**：`before_tool_callback` 直接从 assistant Event 的 `function_call` part 拿到工具名和 arguments；`after_tool_callback` 从 `function_response` part 拿到结果，`args` 按 `call_id` 复用同一轮前面 assistant Event 里的参数，配不上就给 `{}`
- **回调契约**：支持单回调或回调列表、同步函数或 async 函数；返回值全部忽略；回调抛普通 `Exception` 时记录 warning 并继续（fail-open），不影响 DSH 流程；`asyncio.CancelledError` 和 `KeyboardInterrupt` 按取消/中断语义继续向上传播；多个回调按事件顺序逐个 `await`，不并发调度
- **对象与返回值**：回调接收转换后的 Event、`BaseTool` 代理以及 args/response dict 用于读取；回调建议只读，返回值会被忽略。修改这些 Python 侧对象不会影响 DSH 的实际行为，只会影响用户看到的 Python 侧事件内容（trace、yield 和写入 Session 的 Event）；是否依赖修改由开发者自行权衡（`before_model` 的空 `LlmRequest()` 除外，改了不影响 DSH）

## 回调映射

| 回调 | 触发来源 | 运行时传入的参数 | 能读到的内容 | 限制 |
|---|---|---|---|---|
| `before_model_callback` | 本轮第一个转换出 Event 的 DSH frame 触发（不是模型请求发出前） | `(ctx, LlmRequest())` | 无 | 传入空 `LlmRequest`，`model`、`contents`、`config`、`tools_dict` 都为空，改了也不影响 DSH；每轮 run 只触发一次，不按 step 重复 |
| `after_model_callback` | `assistant/message` 转成的 Event | `(ctx, llm_response)` | Event 对象，读取 `content`（text、reasoning、tool calls）、`usage_metadata`、`interrupted` | 不按 delta 触发；模型失败或中止且没有 `assistant/message` 时不触发；Event 没有 `turn_complete=True` 填充，`partial=False`；回调建议只读，修改只影响 Python 侧事件内容，不影响 DSH 实际执行 |
| `before_tool_callback` | assistant Event 里的 `function_call` parts | `(ctx, tool, args, None)` | `tool.name`、`tool.call_id`、`FunctionCall.args` | 不解析 `tool/call` frame；assistant Event 没有 function_call 就不触发；`tool` 是 `BaseTool` 代理，没有真实 description 或 tool schema；不是执行前钩子，DSH 不等回调结束才执行工具；回调建议只读，修改不影响 DSH 工具执行 |
| `after_tool_callback` | `tool/result` Event 里的 `function_response` parts | `(ctx, tool, args, response)` | `tool.name`、`tool.call_id`、`args`、`response={"result": content}`，失败时带 `is_error=True` | `args` 来自同一轮前面 assistant Event 的 function_call 缓存，找不到时为 `{}`；回调建议只读；`args` 来自前面已经 trace/yield 的 assistant Event，修改不影响 DSH 也不保证进入后续 trace/session；DSH 的 tool `meta` 不在 Event 里，不额外传 |

`ModelCallback` / `ToolCallback` 原本允许通过返回值短路或替换结果，但 `DSHAgent` 下返回值会被忽略，不能短路或替换请求、响应和工具结果；需要改 DSH 行为时用 DSH 插件或自定义 runtime。`before_agent_callback` / `after_agent_callback` 仍然走 `BaseAgent` 已有的 `AgentCallbackFilter`，不通过 DSH 协议；本示例只演示 model 和 tool 回调。

## 执行流程

```text
DSHAgent._run_async_impl(ctx)
        │
        │ async for frame in runtime.run(run_input):
        ▼
 event = converter.convert(frame)
        │
        ├── event is None
        │      └─► 不触发回调，继续处理后续 frame
        │
        ├── 本轮第一个 event is not None
        │      └─► before_model_callback(ctx, LlmRequest())   ← 每轮 run 只触发一次，空请求
        │
        ├── event.partial == True（流式 delta）
        │      └─► 不触发回调
        │
        ├── event 带 function_response（来自 tool/result Event）
        │      └─► after_tool_callback(
        │              ctx,
        │              _DSHTool(name=response.name, call_id=response.id),
        │              args=本轮前面 function_call 记录的 args 或 {},
        │              response=function_response.response,
        │          )
        │
        └── event 是 assistant/message Event
               ├─► after_model_callback(ctx, event)
               │
               └─► 遍历 event 里的 function_call parts
                     ├─► 记录 call_id -> args（局部变量，供 after_tool 用）
                     └─► before_tool_callback(
                             ctx,
                             _DSHTool(name=call.name, call_id=call.id),
                             args=call.args,
                             response=None,
                         )
```

回调直接跟着 `converter.convert(frame)` 的 `event` 走，`_run_async_impl` 每轮创建一个 `_CallbackInvoker`，由 `on_event(event)` 触发回调并保存本轮的 `before_model_called` 和 `call_id -> args` 状态；没有单独的 `callbacks.dispatch(frame)` 和 raw frame 解析。`tool/call` frame 本身不产 Event，也不触发回调；`before_tool_callback` 跟着 assistant Event 里的 function call 触发。`call_id -> args` 只是 `_CallbackInvoker` 实例内的 dict，run 结束随实例丢弃，不需要额外的清理逻辑。

## Agent 层级结构说明

本例是单 Agent 示例，DSH 进程内部由 `trpc-jsonrpc-server` / `trpc-session-backend` / `trpc-request-context` 三个框架插件，以及 profile 里的 `weather-tool` 工具插件协作：

```text
dsh_agent (DSHAgent)
├── DSHConfig
│   ├── profile: custom
│   ├── dsh_home: dsh-home
│   └── model: DSHModelProvider(provider=openai, api=OPENAI_COMPLETIONS,
│              base_url=..., models=[...], api_key=...)
├── DSHRuntime
│   ├── trpc-jsonrpc-server      session.event / assistant.delta / status 通知
│   ├── trpc-session-backend
│   └── trpc-request-context
├── callback_recorder
│   ├── before_model_callback    ← 第一个转换 Event  -> 空 LlmRequest
│   ├── after_model_callback     ← assistant Event -> LlmResponse
│   ├── before_tool_callback     ← assistant Event 的 function_call -> (BaseTool, args, None)
│   └── after_tool_callback      ← tool result Event 的 function_response -> (BaseTool, args, response)
│
dsh-home/profiles/custom
└── plugins/weather-tool.mjs
    └── get_weather_report：返回稳定的城市天气 JSON
```

关键文件：

- [examples/dsh_agent_with_callbacks/agent/agent.py](./agent/agent.py)：创建 `DSHAgent` 并挂载四个现有类型的回调
- [examples/dsh_agent_with_callbacks/agent/callbacks.py](./agent/callbacks.py)：`CallbackRecorder` 记录回调参数并打印每个回调事件
- [examples/dsh_agent_with_callbacks/agent/config.py](./agent/config.py)：读取 gateway 配置，构造 `DSHConfig` / `DSHModelProvider` / `DSHModel`
- [examples/dsh_agent_with_callbacks/dsh-home/profiles/custom/plugins/weather-tool.mjs](./dsh-home/profiles/custom/plugins/weather-tool.mjs)：`get_weather_report` 工具插件
- [examples/dsh_agent_with_callbacks/dsh-home/profiles/custom/cordis.patch.yml](./dsh-home/profiles/custom/cordis.patch.yml)：把 `weather-tool` 插进 profile
- [examples/dsh_agent_with_callbacks/run_agent.py](./run_agent.py)：运行一轮天气查询并校验回调顺序和参数对象
- [examples/dsh_agent_with_callbacks/.env.example](./.env.example)：环境变量模板

## 关键代码解释

### 1) 注册现有类型的回调（`agent/agent.py`）

```python
callback_recorder = CallbackRecorder()


def create_agent() -> DSHAgent:
    return DSHAgent(
        name="dsh_agent",
        description="A DeepSeek Harness agent with model and tool callbacks.",
        dsh_conf=get_dsh_conf(),
        before_model_callback=callback_recorder.before_model,
        after_model_callback=callback_recorder.after_model,
        before_tool_callback=callback_recorder.before_tool,
        after_tool_callback=callback_recorder.after_tool,
    )
```

四个字段的类型分别是 `ModelCallback` / `ToolCallback`，和 `LlmAgent` 的定义一致；都支持单个 callable 或 callable 列表、同步函数或 async 函数。回调签名分别是 `(ctx, llm_request)`、`(ctx, llm_response)`、`(ctx, tool, args, response)`，返回值和在 `LlmAgent` 下一样允许返回，但在 `DSHAgent` 下会被忽略。

### 2) 读取现有回调参数（`agent/callbacks.py`）

```python
def before_model(self, ctx: InvocationContext, llm_request: LlmRequest) -> None:
    self._record("before_model", llm_request)
    print(f"\n🔔 [before_model] model={llm_request.model!r}", flush=True)


async def after_model(self, ctx: InvocationContext, llm_response: LlmResponse) -> None:
    self._record("after_model", llm_response)
    text, reasoning, calls = _response_parts(llm_response)
    usage = llm_response.usage_metadata
    print(f"\n🤖 [after_model] text={_short(text)!r} reasoning={_short(reasoning)!r} "
          f"tool_calls=[{calls}] usage=(...)", flush=True)


def before_tool(self, ctx: InvocationContext, tool: BaseTool,
                args: dict[str, Any], response: Any) -> None:
    call_id = getattr(tool, "call_id", None)
    self._record("before_tool", (tool.name, call_id, dict(args)))
    print(f"🛠️  [before_tool] call_id={call_id} name={tool.name} "
          f"arguments={_json_text(args)} response={response}", flush=True)
```

`before_model` 收到的是空 `LlmRequest()`，所以 `model=None`；`after_model` 收到的是转换后的 Event，`Event` 继承自 `LlmResponse`，可以直接按 `llm_response.content.parts` 读取 `text`、`reasoning`、`function_call`，`usage_metadata` 是标准 `GenerateContentResponseUsageMetadata`。`tool` 是内部 `BaseTool` 代理，`tool.name` 是 DSH 工具名，代理上额外带本次 `call_id`；`args` 是普通 dict，解析失败时为 `{"raw": ...}`，非对象 JSON 为 `{"value": ...}`。`after_tool_callback` 的 `response` 是转换后 `FunctionResponse.response` dict：正常时是 `{"result": ...}`，出错时带 `{"is_error": True}`，不包含 DSH 的 `meta`。回调修改这些 Python 侧对象不会影响 DSH 执行，只会影响用户看到的 Event 内容，回调建议只读；尤其 `after_tool` 的 `args` 来自前面已经 trace/yield 的 assistant Event，修改不保证进入后续 trace/session；`before_tool_callback` 不是执行前钩子，DSH 不会等回调结束才执行工具。

### 3) 触发顺序与结果校验（`run_agent.py`）

一轮天气查询在 DSH 里通常包含两个 step：第一个 step 让模型决定调用 `get_weather_report`，工具结果返回后第二个 step 生成最终回答。正常路径下的回调顺序为：

```text
before_model → after_model → before_tool → after_tool → after_model
```

示例按回调集合和相对顺序校验，不硬编码固定前缀；同时校验：

- `before_model` 只触发一次，收到空 `LlmRequest`
- 至少一个 `after_model` 收到完整 `LlmResponse`（`partial=False`），`content` 里的 `function_call` 包含 `get_weather_report({"city": "Beijing"})`，`usage_metadata` 不为空
- `before_tool` 和 `after_tool` 的 `tool.name`、`call_id`、`args` 一致，`after_tool` 的 `response["result"]` 包含 Beijing 和 25°C
- 从所有 `after_model` 的文本中能找到最终回答文本

## 环境要求

- Python3.10+，推荐 Python3.12
- 项目根目录的 `venv` 已安装项目依赖和 DSH SDK，如下所示：

```bash
pip install -e ".[dsh]"
```

## 运行步骤

### 配置环境变量

在 [examples/dsh_agent_with_callbacks/.env.example](./.env.example) 中参考配置，复制为 `.env` 后填写（或通过 `export`）：

- `TRPC_AGENT_API_KEY`
- `TRPC_AGENT_BASE_URL`
- `TRPC_AGENT_MODEL_NAME`

### 运行命令

```bash
cd examples/dsh_agent_with_callbacks
python3 run_agent.py
```

## 运行结果（实测）

```text
session=d6208bb7-0704-4777-829b-1fa676941e33

📝 User: What's the current weather in Beijing? Use the weather tool and answer with the result.
🤖 Assistant:
🔔 [before_model] model=None

🤖 [after_model] text='' reasoning='The user asks for the current weather in Beijing using the weather tool. This is a simple, direct request. I should call...' tool_calls=[get_weather_report({"city": "Beijing"})] usage=(input=8729 output=81 total=8810) interrupted=None
🛠️  [before_tool] call_id=call_e2ed4b1e3e64400185e60c4e name=get_weather_report arguments={"city": "Beijing"} response=None

🔧 [Tool Call: get_weather_report({'city': 'Beijing'})]
📊 [after_tool] call_id=call_e2ed4b1e3e64400185e60c4e name=get_weather_report arguments={"city": "Beijing"} content='{"city":"Beijing","temperature":"25°C","condition":"Sunny","humidity":"60%"}' is_error=False meta=None
📊 [Tool Result: {'result': '{"city":"Beijing","temperature":"25°C","condition":"Sunny","humidity":"60%"}'}]
The current weather in Beijing is:

- **Temperature:** 25°C
- **Condition:** Sunny
- **Humidity:** 60%
🤖 [after_model] text='The current weather in Beijing is: - **Temperature:** 25°C - **Condition:** Sunny - **Humidity:** 60%' reasoning='' tool_calls=[] usage=(input=8842 output=32 total=8874) interrupted=None

callback events: ['before_model', 'after_model', 'before_tool', 'after_tool', 'after_model']
model and tool callbacks verified
```

## 结果分析（是否符合要求）

结论：**符合本示例测试要求**。

- **before_model 只触发一次**：只在收到第一个转换出 Event 的 frame 时触发，收到空 `LlmRequest`，第二个 step 不再重复触发
- **after_model 按响应触发**：流式 delta 没有触发回调，每次 `assistant/message` 只触发一次，能读到完整的 `LlmResponse`（text、reasoning、tool_calls、usage、interrupted）
- **before_tool / after_tool 信息正确**：`before_tool` 从 assistant Event 的 function call 拿到工具名和参数；`after_tool` 从 tool result Event 拿到 `response["result"]`，并按 `call_id` 复用前面的参数
- **回调不影响流程**：示例回调只读取对象、不改内容，事件流仍正常输出 partial 文本、工具调用、工具返回和最终回答
- **执行结果正确**：最终回答包含北京 Sunny、25°C、60% humidity，和 `weather-tool.mjs` 的固定返回值一致

## 适用场景建议

- 需要记录 LLM 调用边界、token usage、工具调用审计日志：适合使用本示例
- 需要复用与 `LlmAgent` 相同签名的回调，在不改 DSH 协议和 JS 插件的前提下观察模型与工具事件：适合使用本示例
- 需要修改发给 DSH 的请求、拦截工具执行或短路模型响应：当前 Event 回调不支持，回调返回值会被忽略；回调建议只读，修改 Python 侧 Event 不会改变 DSH 的执行，需要由 DSH 插件或自定义 runtime 实现
- 需要按用户隔离 workspace 或切换模型/API key：见 `examples/dsh_agent`、`examples/dsh_agent_with_custom`
- 需要 DSH 工具执行期间插话（steering）：见 `examples/dsh_agent_with_steering`

**完整示例：** [examples/dsh_agent_with_callbacks](./)
