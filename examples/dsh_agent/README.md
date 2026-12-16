# DSH Agent 基础能力示例

本示例演示如何基于 `DSHAgent` 把 DeepSeek Harness（DSH）作为 Agent runtime，并验证 `DSH Runtime + Tool Calling + Session JSONL 持久化` 的核心链路是否正常工作。

## 关键特性

- **DSH Runtime 接入**：`DSHAgent` 通过 `DSHRuntime` 拉起 `dsh` 子进程，Python 侧不手写 stdio transport
- **框架托管会话快照**：`DSHAgent` 默认 `custom_persistent=False`，每轮 JSONL 写入 `SessionService.state`；首轮 create，后续 seed + resume
- **用户级 workspace 隔离**：`custom_dsh_input` 按 `user_id` 设置 `cwd`，不同用户各写各的 `dsh-workspace/<user_id>`
- **流式事件转换**：DSH 的 `session.assistant.delta` / `session.event` / `session.status` 转成 tRPC Event，包含工具调用与工具返回
- **模型 route 自动生成**：`DSHConfig.model` 接受 `DSHModelProvider` 或列表，按 `api` 生成 `llm-pi-ai` route 和模型目录；`custom_dsh_input` 可按轮调整 `run_input.model`
- **两轮工具调用验证**：同一 session 第一轮写 `hello.txt`，第二轮读回文件里的数字，验证跨轮恢复和 workspace 写入

## Agent 层级结构说明

本例是单 Agent 示例，DSH 进程内部由 `trpc-jsonrpc-server` / `trpc-session-backend` / `trpc-request-context` 三个 JS 插件协作：

```text
dsh_agent (DSHAgent)
├── DSHConfig
│   ├── profile: custom
│   ├── dsh_home: dsh-home
│   └── model: DSHModelProvider(provider=openai, api=OPENAI_COMPLETIONS, base_url=..., models=[...], api_key=...)
├── DSHRuntime
│   ├── trpc-jsonrpc-server
│   ├── trpc-session-backend
│   └── trpc-request-context
└── custom_dsh_input
    └── cwd: dsh-workspace/<user_id>
```

关键文件：

- [examples/dsh_agent/agent/agent.py](./agent/agent.py)：构建 `DSHAgent`、按用户设置 workspace
- [examples/dsh_agent/agent/config.py](./agent/config.py)：环境变量读取，构造 `DSHConfig` / `DSHModelProvider` / `DSHModel`
- [examples/dsh_agent/run_agent.py](./run_agent.py)：测试入口，执行 2 个用户 × 2 轮对话
- [examples/dsh_agent/dsh-home/profiles/custom](./dsh-home/profiles/custom)：DSH profile 模板，可在这里加工具、policy、skills

## 关键代码解释

这一节用于快速定位“Agent 组装、会话恢复、事件输出、Profile 定制”四条核心链路。

### 1) Agent 组装与模型配置（`agent/agent.py` + `agent/config.py`）

- 使用 `DSHAgent` 组装 DSH Agent，传入 `DSHConfig` 与可选的 `custom_dsh_input`
- `DSHConfig.model` 接受 `DSHModelProvider` 或 `DSHModelProvider` 列表，框架把每个 provider 生成一条 `llm-pi-ai` route，`api` 选择协议，`base_url` 写进 `baseURL`，`models` 作为该 route 的模型目录
- `DSHModelProvider.api_key` 是部署级默认凭据，框架为每个 provider 注入独立的环境变量并在 route 里通过 `apiKeyEnv` 引用
- `DSHModel.default` 决定默认模型：只有一个 `DSHModel` 时自动作为默认模型，不修改 `default` 字段；有多个时要求且只能有一个 `DSHModel(default=True)`，否则 `DSHConfig` 构造时报错
- `DSHConfig.model` 的 provider/model 列表在 `DSHAgent.init()` 启动 DSH 进程前固定，运行期不支持动态增删或替换；变更模型列表需要重启进程
- `custom_dsh_input` 可以按轮修改 `run_input.model.provider`、`run_input.model.model`、`run_input.model.reasoning_effort`，或整体替换 `DSHRunModel`；不显式设置 `reasoning_effort` 时，回调结束后按最终选中的模型从 `DSHModel` 目录解析对应值，显式设置优先
- `run_input.model=None` 表示本轮使用 runtime 默认模型（`DSHConfig.model` 的默认模型或 profile 的 `agent-default-model`），不会沿用上一轮切换过的模型；要沿用上一轮模型需要显式传入同一个 `DSHRunModel`
- 模型切换时上下文窗口检查、历史压缩和溢出恢复由 DSH 的 `compaction-basic` 处理，Python 侧只传本轮模型选择，不做 token 预估或历史截断
- `DSHConfig.model=None` 时不生成 route，由 DSH profile 管理默认模型：需要同时在 `cordis.patch.yml` 里配置 `llm-pi-ai` provider 和 `agent-default-model`，只配 provider 时仍会使用 base profile 的默认模型（默认 `deepseek-official/deepseek-flash`）；这种模式下框架不校验 `run_input.model`

### 2) 会话快照与跨轮恢复（`DSHRuntime` + `trpc-session-backend`）

- `DSHAgent` 默认 `custom_persistent=False`：框架从 `Session.state` 读取 JSONL，随 `session/trpc-prompt` 传给 DSH
- 首轮 `jsonl` 为空，JS 插件走 `ctx.agents.create()`，由 DSH 构造 session header
- 后续轮 `jsonl` 非空，`trpc-session-backend` 先 seed 再 `ctx.agents.resume()`；每轮结束通过 `session/trpc-jsonl` 取回最终 JSONL
- `DSHAgent(custom_persistent=True)` 时框架不读不写 `Session.state`，由用户 profile 里的 `SessionPersistence` 插件负责存取

### 3) 流式事件与工具输出（`run_agent.py`）

- 使用 `runner.run_async(...)` 消费事件流
- `event.partial=True` 时打印文本分片
- 完整事件中区分并打印：
  - `function_call`（工具调用）
  - `function_response`（工具返回）
- DSH 的 `session.assistant.delta` / `session.event` / `session.status` 已经由 `DSHAgent` 转成 tRPC Event，业务侧不用直接订阅 DSH

### 4) DSH Profile 与 JS 插件

- `dsh-home/profiles/custom` 是 profile 模板：`package.json` 声明 bundle，`cordis.patch.yml` 放业务自己的 DSH patch
- 框架启动时把框架 JS 插件复制到 `<profile_dir>/.trpc-agent-XXXX/plugins/`，再通过临时 patch 注入；`destroy()` 时清理
- `RunConfig.custom_data` 会原样进入 `session/trpc-prompt.meta`，profile 插件可通过 `trpcRequestContext` 读取
- 要加业务工具、policy、skills，直接改 `cordis.patch.yml` 或 `package.json`；不需要改 Python 侧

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

## 构建步骤

```bash
git clone https://github.com/trpc-group/trpc-agent-python.git
cd trpc-agent-python
python3 -m venv venv
source venv/bin/activate
pip install -e ".[dsh]"
```

## 运行步骤

### 配置环境变量

在 [examples/dsh_agent/.env.example](./.env.example) 中参考配置，复制为 `.env` 后填写（或通过 `export`）：

- `TRPC_AGENT_API_KEY`
- `TRPC_AGENT_BASE_URL`
- `TRPC_AGENT_MODEL_NAME`

### 运行命令

```bash
cd examples/dsh_agent
python3 run_agent.py
```

## 运行结果（实测）

```text
===== user: alice =====
🆔 Session ID: c3d2b8ad...
📝 User: 请在当前工作目录下创建 hello.txt，文件内容只写 42。完成后只回复 done。
🤖 Assistant:
🔧 [Tool Call: write({'file_path': 'hello.txt', 'content': '42'})]
📊 [Tool Result: {'result': '<path>.../dsh-workspace/alice/hello.txt</path>\n<type>file</type>\n<content>\nCreated file\n</content>'}]
done

📝 User: 读取 hello.txt，只回答文件里的数字。
🤖 Assistant:
🔧 [Tool Call: read({'file_path': 'hello.txt'})]
📊 [Tool Result: {'result': '<path>.../dsh-workspace/alice/hello.txt</path>\n<type>file</type>\n<content>\n1: 42\n\n(End of file - total 1 lines)\n</content>'}]
42

📁 User workspace: .../dsh-workspace/alice
✅ hello.txt = 42

===== user: bob =====
🆔 Session ID: 96ac8b71...
📝 User: 请在当前工作目录下创建 hello.txt，文件内容只写 7。完成后只回复 done。
🤖 Assistant:
🔧 [Tool Call: write({'file_path': '/workspace/.../dsh-workspace/bob/hello.txt', 'content': '7'})]
📊 [Tool Result: {'result': '<path>.../dsh-workspace/bob/hello.txt</path>\n<type>file</type>\n<content>\nCreated file\n</content>'}]
done

📝 User: 读取 hello.txt，只回答文件里的数字。
🤖 Assistant:
🔧 [Tool Call: read({'file_path': '/workspace/.../dsh-workspace/bob/hello.txt'})]
📊 [Tool Result: {'result': '<path>.../dsh-workspace/bob/hello.txt</path>\n<type>file</type>\n<content>\n1: 7\n\n(End of file - total 1 lines)\n</content>'}]
7

📁 User workspace: .../dsh-workspace/bob
✅ hello.txt = 7
```

## 结果分析（是否符合要求）

结论：**符合本示例测试要求**。

- **工具调用正确**：第一轮调用 `write` 创建文件，第二轮调用 `read` 读取文件，工具参数符合用户意图
- **跨轮会话恢复正确**：第一轮快照写入 `Session.state`，第二轮 seed + resume 后能读回同一个文件并回答 `42` / `7`
- **用户隔离正确**：alice 和 bob 的 `hello.txt` 分别落在各自的 `dsh-workspace/<user_id>` 下，互不影响
- **模型配置生效**：`DSHConfig.model` 生成的 `llm-pi-ai` route 和 `initialize` 的模型选择正常工作
- **事件转换正常**：DSH 的流式 delta 和 tool call / tool result 都能转成 tRPC Event 并打印

## 适用场景建议

- 需要把 DSH 作为 Agent runtime，并复用 DSH 的 tools / skills / profile：适合使用本示例
- 需要框架托管会话 JSONL、按用户隔离 workspace：适合使用本示例
- 需要验证标准 `LlmAgent` 的工具调用与提示词注入：建议使用 `examples/llmagent`
- 需要按用户或按请求自定义 API key（`DSHRunModel.api_key`）：见 `examples/dsh_agent_with_custom`
- 需要运行时切换模型或自定义 provider：当前示例不覆盖，后续单独补充插件示例
