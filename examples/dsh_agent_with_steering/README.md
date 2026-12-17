# DSHAgent Steering 插话示例

本示例演示 DSHAgent 的 steering（插话）能力：用户先问 Beijing 的天气，模型发起天气工具调用后，示例通过另一个 Runner 发送一条修正消息。工具还在跑的时候 DSHAgent 就把这条消息发给了 DSH，DSH 在下一个 step 开头连同工具结果一起交给模型，模型在同一个 turn 内改为查询 Shanghai。

## 关键特性

- **工具执行期间插话**：profile 里带一个耗时 2 秒的 `get_weather_report` 工具；插话在工具返回之前到达 DSH，下一个 step 的模型请求同时带着工具结果和插话
- **和其他 steering 示例同一条链路**：Beijing → 插话改成 Shanghai → `['Beijing', 'Shanghai']`，文案、数据和校验与 `llmagent_with_steering`、`claude_agent_with_steering`、`langgraph_agent_with_steering` 一致
- **插话进 DSH 历史**：插话内容作为 `user/message` 追加到 DSH 会话 JSONL，带 `[USER STEERING …]` marker
- **tRPC 侧同步落库**：插话同时落一条不可见 steering Event，客户端事件流里看不到

## 执行流程

```text
user: Beijing 天气
  │
  ▼
step 1   模型请求 #1 → tool call get_weather_report("Beijing") → 工具跑 2s
           │
           │  tool/call 事件到达，示例在循环体里 send_steering("改成 Shanghai")
           │  → DSHAgent 在这个 frame 的检查点发 session/trpc-steer（工具还在跑）
           ▼
step 2   开头 claim 到插话 → 模型请求 #2 = Beijing 工具结果 + 插话
         → tool call get_weather_report("Shanghai") → 工具跑 2s
  │
  ▼
step 3   模型请求 #3 = Shanghai 工具结果 → 最终回答 Shanghai 天气
  │
  ▼
turn/end completed
```

## Agent 层级结构说明

本例是单 Agent 示例，DSH 进程内部由 `trpc-jsonrpc-server` / `trpc-session-backend` / `trpc-request-context` 三个框架插件加一个示例工具插件协作：

```text
dsh_agent (DSHAgent)
├── DSHConfig
│   ├── profile: custom
│   ├── dsh_home: dsh-home
│   └── model: DSHModelProvider(provider=openai, api=OPENAI_COMPLETIONS, base_url=..., models=[...], api_key=...)
├── DSHRuntime
│   ├── trpc-jsonrpc-server      session/trpc-prompt | session/trpc-cancel | session/trpc-steer | session/trpc-jsonl
│   ├── trpc-session-backend
│   └── trpc-request-context
└── custom_dsh_input
    └── cwd: dsh-workspace/<user_id>

dsh-home/profiles/custom
└── plugins/weather-tool.mjs     get_weather_report(city)：耗时 2s 的天气工具
```

关键文件：

- [examples/dsh_agent_with_steering/agent/agent.py](./agent/agent.py)：构建 `DSHAgent`、按用户设置 workspace
- [examples/dsh_agent_with_steering/agent/config.py](./agent/config.py)：环境变量读取，构造 `DSHConfig` / `DSHModelProvider` / `DSHModel`
- [examples/dsh_agent_with_steering/dsh-home/profiles/custom/plugins/weather-tool.mjs](./dsh-home/profiles/custom/plugins/weather-tool.mjs)：`get_weather_report` 工具，返回的天气数据和其他 steering 示例一致
- [examples/dsh_agent_with_steering/dsh-home/profiles/custom/cordis.patch.yml](./dsh-home/profiles/custom/cordis.patch.yml)：把 `weather-tool` 插进 profile
- [examples/dsh_agent_with_steering/run_agent.py](./run_agent.py)：发送 steering，校验 Beijing → Shanghai 的工具调用顺序

## 关键代码解释

### 1) Steering 链路（`DSHAgent` + `trpc-jsonrpc-server`）

`DSHAgent` 跟 Cancel 一样按 frame 轮询：每收到一个 frame 调一次 `ctx.consume_steering()`，有内容就发 `session/trpc-steer`；server 调 `agent.steer()`，把消息放进 next-step inbox，DSH 在下一个 step 开头 claim 并 append 成 `user/message`。

```text
DSHAgent._run_async_impl                     DSHRuntime            dsh server
        │                                        │                     │
        ├── async for frame in run() ───────────►│── trpc-prompt ─────►│
        │◄── frame ──────────────────────────────│◄── notifications ───│
        │    yield event                         │                     │
        │    consume_steering()                  │                     │
        │      └─ 有内容 ── steer(sid, blocks) ─►│── trpc-steer ──────►│ agent.steer(msg)
        │                                        │◄── { accepted } ────│
        │◄── 不可见 steering Event               │                     │
        │    继续 for                            │◄── user/message ────│ 下一个 step claim
        │◄── frame ──────────────────────────────│◄── notifications ───│
        │    for 结束 → 落快照                    │◄── status idle ─────│
```

发给 DSH 的内容带 `[USER STEERING — sent while the task was running]` marker，tRPC 侧落的是同一份内容。server 回 `{ accepted: false }`（turn 已结束）时不落 tRPC 事件，只打 warning。

### 2) 为什么插话能和工具结果一起给模型

DSH 的 `steer()` 把消息放进 next-step inbox，turn loop 只在每个 step 开头 claim 一次，所以关键是插话能不能赶在下一个 step 开头之前到达 DSH。

Runner 是直接透传 agent 事件的：消费方循环体跑完之后才向 agent 要下一个事件，`DSHAgent` 这才会恢复执行 `yield` 后面的检查点。示例在拿到 `tool/call` 事件后直接在循环体里 `await send_steering()`，消息一定先于这个 frame 的检查点进队列，于是 `session/trpc-steer` 在工具执行期间就发出去了，DSH 还没走到 step 2 的 claim，插话和工具结果就进了同一个模型请求。

反过来，如果等工具返回之后才发（从另一个 task 发，或者在 `tool/result` 事件之后才发），DSH 那时已经开了 step 2 并 claim 过空队列，插话要再等一个 step，这一轮会多出一条 Beijing 的中间回答。

### 3) 校验与观察（`run_agent.py`）

- 工具调用按 `(id, name, args)` 去重，收集 `city`，最后断言 `cities[:2] == ["Beijing", "Shanghai"]`、steering 被接受、最终回答非空，通过就打印 `steering verified`
- `DSH snapshot` 打印 `Session.state["_trpc_dsh_session"]` 的事件数、`user/message` 条数和 `turn/end` 的 `reason.kind`。`user/message` 里除了用户输入和插话，还有 DSH 自己注入的 runtime context 快照（cwd、文件策略、审批策略），所以是 3 条
- `session events` 把 tRPC session 里的事件按顺序打印出来，其中 `author=user visible=False` 那条就是插话，文本带 steering marker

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

在 [examples/dsh_agent_with_steering/.env.example](./.env.example) 中参考配置，复制为 `.env` 后填写（或通过 `export`）：

- `TRPC_AGENT_API_KEY`
- `TRPC_AGENT_BASE_URL`
- `TRPC_AGENT_MODEL_NAME`

### 运行命令

```bash
cd examples/dsh_agent_with_steering
python3 run_agent.py
```

## 运行结果（实测）

```text
session=a5432287-0106-4cee-b622-ff4999251ebf
user: What's the current weather in Beijing? Use the weather tool and answer with the result.
assistant:
[1.40s] [function call] get_weather_report({'city': 'Beijing'})
[1.40s] [steering] status=Status(ok=True, error_msg='') text="Sorry, I said it wrong. Please check Shanghai's weather instead. Use the weather tool for Shanghai and answer with that result."

[3.40s] [function response] get_weather_report: {'result': '{"city":"Beijing","temperature":"25°C","condition":"Sunny","humidity":"60%"}'}

[4.21s] [function call] get_weather_report({'city': 'Shanghai'})

[6.21s] [function response] get_weather_report: {'result': '{"city":"Shanghai","temperature":"20°C","condition":"Sunny","humidity":"80%"}'}
No problem — here's the weather for **Shanghai** instead:

- **City:** Shanghai
- **Temperature:** 20°C
- **Condition:** Sunny
- **Humidity:** 80%
function call cities: ['Beijing', 'Shanghai']
final answer: No problem — here's the weather for **Shanghai** instead: ...
DSH snapshot: events=29 user/message=3 turn/end=['completed']
session events:
  [0] author=user visible=True text="What's the current weather in Beijing? Use the weather tool and answer with the result." calls=[] responses=[]
  [2] author=dsh_agent visible=True text='' calls=["get_weather_report({'city': 'Beijing'})"] responses=[]
  [3] author=user visible=False text="[USER STEERING — sent while the task was running]Sorry, I said it wrong. Please check Shanghai's weather instead. ...[/USER STEERING]" calls=[] responses=[]
  [6] author=dsh_agent visible=True text='' calls=["get_weather_report({'city': 'Shanghai'})"] responses=[]
  [8] author=dsh_agent visible=True text="No problem — here's the weather for **Shanghai** instead: ..." calls=[] responses=[]
steering verified
```

## 结果分析（是否符合要求）

结论：**符合本示例测试要求**。

- **插话在工具执行期间送达**：Beijing 工具 1.40s 发起、3.40s 返回，steering 在 1.40s 就进了队列；Shanghai 工具调用在 4.21s 出现，中间没有 Beijing 的回答，说明模型是在同一个请求里看到工具结果和插话的
- **工具调用顺序正确**：`['Beijing', 'Shanghai']`
- **最终回答是 Shanghai 的天气**：20°C、Sunny、80%，和工具返回的数据一致
- **插话进了两边历史**：tRPC session 里有一条 `visible=False` 的 steering 事件，DSH 快照里 `user/message` 多了插话这一条
- **轮次正常结束**：`turn/end` 是 `completed`，steering 不会让 turn 异常

## 适用场景建议

- 需要在 DSHAgent 上验证 Steering：适合使用本示例
- 需要在 DSHAgent 上验证 Cancel：见 `examples/dsh_agent_with_cancel`
- 需要 DSHAgent 的基础能力（工具调用、跨轮恢复、workspace 隔离）：见 `examples/dsh_agent`
- 需要验证 `LlmAgent` / `ClaudeAgent` / `LangGraphAgent` 的插话：见 `examples/llmagent_with_steering`、`examples/claude_agent_with_steering`、`examples/langgraph_agent_with_steering`

**完整示例：** [examples/dsh_agent_with_steering](./)
