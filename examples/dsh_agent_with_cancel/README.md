# DSHAgent 取消功能示例

本示例演示如何基于 `DSHAgent` 验证 Cancel 能力：在 DSH 流式输出和工具执行两个阶段触发取消，确认这一轮被中断、部分输出保留在会话里，并且取消之后同一个 session 还能继续对话。

## 关键特性

- **流式输出期间取消**：收到 10 个文本 delta 后触发 `Runner.cancel_run_async()`，验证已输出的 partial 文本和 `turn/end aborted` 都进了 DSH 快照
- **工具执行期间取消**：profile 里带一个确定性的慢工具 `sleep`；取消信号在工具执行期间到达，工具跑完后本轮被中断
- **取消后会话可用**：同一 session 再问一句，DSH 历史里保留了两轮被中断的 turn，Agent 能说出刚才发生了什么
- **取消只影响当前 session**：`session/trpc-cancel` 按 `sessionId` 定位这一轮的 run，不影响 DSH 进程里的其他 session

## Agent 层级结构说明

本例是单 Agent 示例，DSH 进程内部由 `trpc-jsonrpc-server` / `trpc-session-backend` / `trpc-request-context` 三个框架插件加一个示例工具插件协作：

```text
dsh_agent (DSHAgent)
├── DSHConfig
│   ├── profile: custom
│   ├── dsh_home: dsh-home
│   └── model: DSHModelProvider(provider=openai, api=OPENAI_COMPLETIONS, base_url=..., models=[...], api_key=...)
├── DSHRuntime
│   ├── trpc-jsonrpc-server      session/trpc-prompt | session/trpc-cancel | session/trpc-jsonl
│   ├── trpc-session-backend
│   └── trpc-request-context
└── custom_dsh_input
    └── cwd: dsh-workspace/<user_id>

dsh-home/profiles/custom
└── plugins/sleep-tool.mjs       sleep(seconds)：确定性的慢工具
```

关键文件：

- [examples/dsh_agent_with_cancel/agent/agent.py](./agent/agent.py)：构建 `DSHAgent`、按用户设置 workspace
- [examples/dsh_agent_with_cancel/agent/config.py](./agent/config.py)：环境变量读取，构造 `DSHConfig` / `DSHModelProvider` / `DSHModel`
- [examples/dsh_agent_with_cancel/run_agent.py](./run_agent.py)：测试入口，依次跑三个场景
- [examples/dsh_agent_with_cancel/dsh-home/profiles/custom](./dsh-home/profiles/custom)：DSH profile 模板，`cordis.patch.yml` 插入 `sleep-tool`

## 关键代码解释

### 1) 取消链路（`DSHAgent` + `trpc-jsonrpc-server`）

`DSHAgent` 不另起 task 盯取消信号，跟框架自带 Agent 一样按检查点轮询：每收到一个 frame 看一眼 `ctx.get_cancel_event()`，置位就发一次 `session/trpc-cancel`，之后什么都不做，等 `async for` 自然跑到 idle。

```text
DSHAgent._run_async_impl                     DSHRuntime            dsh server
        │                                        │                     │
  raise_if_cancelled()                           │                     │
  _prepare_run / get_cancel_event()              │                     │
        ├── async for frame in run() ───────────►│── trpc-prompt ─────►│
        │◄── frame ──────────────────────────────│◄── notifications ───│
        │    yield event                         │                     │
        │    cancel_event.is_set() ?             │                     │
        │      └─ 是 ── cancel(sid) ────────────►│── trpc-cancel ─────►│ agent.cancel({ kind: 'user' })
        │                                        │◄── turn/end aborted │
        │◄── frame ──────────────────────────────│◄── status idle ─────│
        │    for 结束                             │                     │
        ├── get_jsonl(sid) ─────────────────────►│── trpc-jsonl ──────►│
        │◄── jsonl ──────────────────────────────│◄── { jsonl } ───────│
        │    yield 不可见 state event             │                     │
        └── cancelled → raise RunCancelledException                    │
```

取消后不立刻抛异常：partial 文本继续给到调用方，`turn/end aborted` 和已经执行的 tool call / result 进快照。快照放进不可见 Event 的 `state_delta`，由 Runner 写回 `Session.state`，下一轮 seed + resume 时模型能看到自己做到一半被打断。

### 2) 触发时机同步（`run_agent.py`）

- 场景 1 用 `asyncio.Event` 在第 10 个文本 delta 到达时 `set()`，主协程 `await` 到信号后调 `runner.cancel_run_async()`
- 场景 2 在 `function_call` 里看到工具名是 `sleep` 时 `set()`。工具执行期间没有 frame，所以取消请求要等 `tool/result` 到达才发出：工具跑完，本轮在下一个 step 之前被中断
- `cancel_run_async()` 的 `timeout` 传 30s：取消要等下一个 frame、idle 和取 JSONL，超过默认的 1s；这个返回值只表示「在 timeout 内确认收尾」，取消是否生效以 `AgentCancelledEvent` 为准

### 3) 快照检查（`run_agent.py`）

每个场景结束后打印 `Session.state["_trpc_dsh_session"]` 的事件数和每一轮 `turn/end` 的 `reason.kind`，用来确认被取消的轮次是 `aborted`、追问那一轮是 `completed`。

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

在 [examples/dsh_agent_with_cancel/.env.example](./.env.example) 中参考配置，复制为 `.env` 后填写（或通过 `export`）：

- `TRPC_AGENT_API_KEY`
- `TRPC_AGENT_BASE_URL`
- `TRPC_AGENT_MODEL_NAME`

### 运行命令

```bash
cd examples/dsh_agent_with_cancel
python3 run_agent.py
```

## 运行结果（实测）

```text
🆔 Session ID: a607da3f...

📋 Scenario 1: cancel during streaming
--------------------------------------------------------------------------------

📝 User: 不要调用任何工具，直接用中文写一篇不少于 800 字的自我介绍，详细说明你能做什么。
🤖 Assistant: 好的，我不调用任何工具，直接用中文为您写一篇自我介绍。

---

## 我的自我介绍

大家好，我是一名由深度求索（DeepSeek）大
⏸️  Requesting cancellation (10 streaming deltas)...

❌ Run was cancelled: DSH run for session session:dsh_agent_cancel_demo:alice:a607da3f-... was cancelled

✓ Cancellation confirmed: True
💡 Cancelled: True; partial text above was kept in the session
📦 DSH snapshot: events=16 turn/end=['aborted']

📋 Scenario 2: cancel during tool execution
--------------------------------------------------------------------------------

📝 User: 请调用 sleep 工具睡眠 5 秒，醒来后只回复 done。不要做别的事。
🤖 Assistant:
🔧 [Tool Call: sleep({'seconds': 5})]

⏸️  Requesting cancellation (sleep tool call)...
📊 [Tool Result: {'result': 'slept for 5 seconds'}]

❌ Run was cancelled: DSH run for session session:dsh_agent_cancel_demo:alice:a607da3f-... was cancelled

✓ Cancellation confirmed: True
💡 Cancelled: True; the tool ran to completion, then the turn was aborted
📦 DSH snapshot: events=28 turn/end=['aborted', 'aborted']

📋 Scenario 3: follow-up after cancellation
--------------------------------------------------------------------------------

📝 User: 刚才发生了什么？请用一句话回答。
🤖 Assistant: 我刚才按照您的要求调用 sleep 工具休眠了 5 秒，然后准时醒来，现在正在回复您。
💡 Cancelled: False; the DSH history kept both aborted turns
📦 DSH snapshot: events=38 turn/end=['aborted', 'aborted', 'completed']
```

## 结果分析（是否符合要求）

结论：**符合本示例测试要求**。

- **流式取消生效**：第 10 个 delta 后发起取消，收到 `AgentCancelledEvent`，快照里这一轮是 `turn/end aborted`，已输出的 partial 文本保留
- **工具期间取消生效**：`sleep` 工具跑满 5 秒返回结果，随后本轮被中断（`turn/end aborted`），没有再进入下一个 step。取消在工具执行期间到达，工具不会被 abort，这是按 frame 轮询的代价
- **会话状态可用**：第三轮正常完成（`turn/end completed`），并且模型能说出前一轮的工具调用，说明 DSH 历史保留了两轮被中断的 turn
- **收尾确认**：`cancel_run_async(timeout=30)` 两次都返回 `True`，取消路径（等 idle → 取 JSONL → 落 state）在 timeout 内完成

## 适用场景建议

- 需要在 DSHAgent 上验证 Cancel：适合使用本示例
- 需要 DSHAgent 的基础能力（工具调用、跨轮恢复、workspace 隔离）：见 `examples/dsh_agent`
- 需要验证 `LlmAgent` / `ClaudeAgent` 的取消：见 `examples/llmagent_with_cancel`、`examples/claude_agent_with_cancel`

**完整示例：** [examples/dsh_agent_with_cancel](./)
