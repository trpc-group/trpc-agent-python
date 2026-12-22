# DSHAgent 设计方案

> **本轮实现范围**：只实现 `DSHAgent` 的 run / session / events 主路径，以及
> `custom_persistent` 两种持久化模式。

## 1. 背景

DeepSeek Harness（dsh）是 DeepSeek 开源的 Agent Harness（Agent 运行时），核心设计是 **everything-is-a-plugin**（基于 Cordis）：模型、工具、skill、sandbox、session 持久化、CLI/Web UI 都可以作为插件存在。官方提供了一批基础插件，社区也在围绕 `dsh-plugin` 持续贡献；业务可以按自己的场景写私有插件，再通过 profile + patch 组合进 runtime。

```text
DeepSeek Harness 插件生态
├─ 官方插件
│  ├─ model provider / tool / skill
│  ├─ sandbox / session persistence
│  ├─ terminal / subagent / workflow
│  └─ CLI / Web UI
├─ 社区插件
│  ├─ search / browser / database
│  └─ integration / community tools
└─ 业务插件
   ├─ 私有工具 / 数据接入
   └─ 权限 / 审计 / 流程
        │
        ▼
   profile + patch 组合
        │
        ▼
   dsh runtime
```

这带来两个直接好处：

- 业务不用从零实现 Agent loop、工具调用、沙箱、会话存储这些底座，按需选插件即可。
- 同一个 runtime 可以通过不同 profile/patch 组合出不同形态，官方、社区、业务插件可以混用。框架插件和用户插件也可以分层组合，不需要把业务插件合并进框架。

但 dsh 本身是 Node.js runtime/CLI，通常以本地进程或 Web UI 的方式运行。业务要把它部署成 tRPC 服务，还需要自己解决进程生命周期、会话映射、多用户 / 多 session 隔离、事件流适配、可观测性和部署这些问题。这些恰好是 tRPC-Agent 已经提供的服务能力。与其让每个业务把 dsh 包一遍，不如在框架里提供一个统一的 DSHAgent。

所谓生态扩展 Agent，是把外部 Agent runtime 接进 tRPC-Agent 的 Agent 接口，让它像普通 Agent 一样参与编排、会话和服务化，而不是再造一套 Agent 框架。

```text
┌────────────────────────────────────────────┐
│  tRPC-Agent 业务代码 / tRPC 服务           │
└──────────────────────┬─────────────────────┘
                       │
                       ▼
┌────────────────────────────────────────────┐
│  DSHAgent（生态扩展 Agent）                │
└──────────────────────┬─────────────────────┘
                       │ Python SDK / stdio JSON-RPC
                       ▼
┌────────────────────────────────────────────┐
│  dsh runtime（Node.js 进程）               │
└──────────────────────┬─────────────────────┘
                       │
                       ▼
                       官方 / 社区 / 业务插件
```

DSHAgent 的定位是：**不替代 dsh，也不把 dsh 插件重写成 Python。** 它把 dsh runtime 作为 Agent 的执行后端接进来，让 dsh 的插件生态和业务定制插件可以直接用在 tRPC 服务里。具体来说，DSHAgent 通过 dsh 官方 Python SDK 以 stdio JSON-RPC 控制 dsh 子进程，业务侧不用直接管 Node 进程。对业务来说，使用方式仍然是一个 tRPC-Agent Agent；对 dsh 来说，插件、profile、session 这些机制保持不变。

```text
直接部署 dsh
  业务代码 ──► dsh CLI / Web ──► 插件
  进程、会话、协议、多租户、部署都要自己接

通过 DSHAgent
  业务代码 ──► tRPC-Agent 服务 ──► DSHAgent ──► dsh runtime ──► 插件
  复用 tRPC 服务能力，保留 DSH 插件生态
```

适合的场景：

- 已经有 dsh Agent 或插件，想部署成 tRPC 服务，复用 tRPC-Agent 的模型接入、会话、观测和部署能力。
- 已经在用 tRPC-Agent，想直接使用 dsh 的 Agent loop、工具、skill、sandbox 等能力，不想再维护一套 Node 服务。
- 新业务想同时使用 tRPC-Agent 和 dsh 的生态，按需组合。

DSH 目前还是 developer preview，插件和协议仍在快速迭代。DSHAgent 把这层变化收在适配层里，业务侧尽量只依赖 tRPC-Agent 的 Agent 接口。

## 2. 架构设计

### 2.1 整体架构

```text
┌──────────────────────────────────────────────────────────────┐
│ tRPC-Agent Runner                                            │
│                                                              │
│ run_async / tRPC Event                                       │
└──────────────────────────────┬───────────────────────────────┘
                               │
                               ▼
┌──────────────────────────────────────────────────────────────┐
│ DSHAgent                                                     │
│                                                              │
│ DSHRuntime (Python) lifecycle / request + notification       │
│ 私有事件转换             notification → tRPC Event           │
│ custom_persistent=False  jsonl 由框架托管                    │
│ custom_persistent=True   jsonl 由用户插件托管                │
└───────────────┬──────────────────────────────┬───────────────┘
                │                              │
                │ session/trpc-prompt          │ read/write
                │   sessionId + contentBlocks  │ dsh jsonl
                │   + jsonl + cwd + meta       │
                │                              ▼
                │                          ┌──────────────────────────────┐
                │                          │ SessionService               │
                │                          │                              │
                │                          │ state: dsh jsonl             │
                │                          │ event: tRPC Event            │
                │                          └──────────────────────────────┘
                │
                │ stdio JSON-RPC（request + notification）
                ▼
┌──────────────────────────────────────────────────────────────┐
│ DSHProcess                                                   │
│                                                              │
│ trpc-jsonrpc-server                                          │
│   ├── session/trpc-prompt   首轮 create / 后续 resume        │
│   └── 通知：assistant.delta / event / status                 │
│                                                              │
│ trpc-session-backend                                         │
│   ├── 首轮 create：接收 DSH header                           │
│   ├── 后续轮从请求 jsonl 构建 session                        │
│   ├── append 更新内存                                        │
│   └── flush 导出 jsonl                                       │
│                                                              │
│ DSH AgentLoop / tools / skills                               │
└──────────────────────────────────────────────────────────────┘
                ▲
                │ trpc plugins patch（file:// 插件）
                │
┌───────────────┴──────────────────────────────────────────────┐
│ DSH Plugins                                                  │
│                                                              │
│ trpc plugins (js)              user plugins (js)             │
│ ├── trpc-jsonrpc-server        ├── business tools            │
│ ├── trpc-session-backend       ├── policy                    │
│ └── trpc-request-context       └── skills                    │
└──────────────────────────────────────────────────────────────┘
```

一次请求：

```text
 Runner              DSHAgent           SessionService               DSHProcess
   │                     │                     │                         │
   │                     │ run_async(request)  │                         │
   ├────────────────────►│                     │                         │
   │                     │                     │                         │
   │                     │ read Session.state  │                         │
   │                     ├────────────────────►│  （首轮 jsonl 为空）     │
   │                     │                     │                         │
   │                     │ session/trpc-prompt │                         │
   │                     │ { sessionId,        │                         │
   │                     │   contentBlocks,    │                         │
   │                     │   jsonl,            │                         │
   │                     │   cwd?, meta,       │                         │
   │                     │   model? }          │                         │
   │                     ├─────────────────────┼────────────────────────►│
   │                     │                     │                         ├── jsonl 为空?
   │                     │                     │                         │   ├─ create
   │                     │                     │                         │   └─ seed + resume
   │                     │                     │                         ├── agentOptions = defaultModel
   │                     │                     │                         ├── req.model ?? defaultModel
   │                     │                     │                         │    → agent.model.select() (不同时)
   │                     │                     │                         ├── agent.followup(input)
   │                     │◄── {messageId} ─────┼─────────────────────────┤ receipt
   │                     │◄── session.assistant.delta ───────────────────┤  流式 chunk
   │◄── tRPC Event ──────┤                     │                         │
   │                     │◄── session.event(tool/call) ──────────────────┤
   │◄── tRPC Event ──────┤                     │                         │
   │                     │◄── session.event(tool/result) ────────────────┤
   │◄── tRPC Event ──────┤                     │                         │
   │                     │◄── session.event(turn/end) ───────────────────┤
   │                     │◄── session.status(idle) ──────────────────────┤
   │                     │                     │                         │
   │                     │ session/trpc-jsonl  │                         │
   │                     ├─────────────────────┼────────────────────────►│
   │                     │◄── {jsonl} ─────────┼─────────────────────────┤
   │                     │ write_state_delta   │                         │
   │                     │ { jsonl }           │                         │
   │                     ├────────────────────►│                         │
   │                     │                     │                         │
   │◄── final response ──┤                     │                         │
   │                     │                     │                         │
```

上面的时序是 `custom_persistent=False` 的默认路径。`custom_persistent=True` 时去掉 SessionService 的 JSONL 读写，prompt 里也不带 `jsonl`，由用户 profile 里的插件负责持久化，见 `### 2.3 JSONL 持久化模式`。

### 2.2 用户用法

**安装。**

```sh
pip install "trpc-agent-py[dsh]"
```

`dsh` extra 会带上 DSH Python SDK 和 runtime 依赖；安装后确认 `dsh` 命令可用：

```sh
dsh --version
```

**创建 profile。**

用 `dsh` 命令生成一个 profile 目录，后续所有 DSH 插件都放在这里：

```sh
export DSH_HOME="./dsh-home"

dsh --profile my-agent \
  --from-default-profile sdk \
  --dump-default-config >/dev/null
```

生成：

```text
$DSH_HOME/profiles/my-agent/
├── package.json
├── cordis.yml
├── cordis.patch.yml
└── ...
```

`--from-default-profile` 是破坏性重置：目标 profile 已存在时会被重建，第一次创建时用即可。

**快速示例。**

模型和 profile 一起放在 `DSHConfig` 里：

```python
from trpc_agent_sdk.plugins.dsh import DSHAgent
from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI

agent = DSHAgent(
    name="my_agent",
    dsh_conf=DSHConfig(
        profile="my-agent",
        dsh_home="dsh-home",
        model=DSHModelProvider(
            provider="team-gateway",
            api=DSHProviderAPI.OPENAI_COMPLETIONS,
            base_url="https://gateway.example/v1",
            models=[DSHModel(id="deepseek-chat")],
            api_key="...",
        ),
    ),
)
```

`DSHAgent` 还提供 `custom_persistent=False`，默认由框架托管 JSONL；设为 `True` 时框架不传 `jsonl`，由用户 profile 里的 Node.js 插件负责存取，见 `### 2.3 JSONL 持久化模式`。

**配置 DSHConfig。**

`DSHConfig` 分三组：启动参数、工作目录、模型。字段按需填写，常用字段如下：

| 字段 | 作用 | 说明 / 示例 |
|---|---|---|
| `dsh_bin` | 自定义 dsh 可执行文件 | 不填时用 SDK 自带的 runtime |
| `dsh_home` | DSH 的 home 根目录 | 必填；`profiles/`、`attachments/`、`storages/` 都在下面 |
| `profile` | profile 名字，不是路径 | 必填；`profile="my-agent"` 对应 `<dsh_home>/profiles/my-agent`，需要用户先创建 |
| `patches` | 额外的 DSH patch 文件 | 例如 `patches=("my.patch.yml",)` |
| `model` | provider route 和模型目录 | `DSHModelProvider` 或 `list[DSHModelProvider]`；`None` 表示由 DSH profile 管 route 和默认模型，框架不校验 `DSHRunInput.model`。多个模型时通过 `DSHModel(default=True)` 指定唯一默认模型。模型列表在 `DSHAgent.init()` 启动 DSH 进程前固定，运行期不支持增删或替换 |
| `runtime_cwd` | dsh 进程的工作目录，也是新会话的默认 cwd | 不填时用 Python 进程 cwd |
| `env` | 给 dsh 子进程的额外环境变量 | 代理、profile 凭据等；provider `api_key` 会用独立的 `TRPC_DSH_<PROVIDER>_API_KEY` 环境变量注入 |
| `initialize_timeout_seconds` | 启动握手的超时时间 | 秒 |
| `request_timeout_seconds` | 单次请求等待 DSH 响应的超时时间 | 秒；`None` 表示不设上限 |
| `shutdown_timeout_seconds` | 关闭 DSH 进程的超时时间 | 秒 |

`DSHModelProvider` 的字段：

| 字段 | 作用 |
|---|---|
| `provider` | DSH 的 provider route key，也是 `selection.provider`；不是协议名 |
| `api` | `DSHProviderAPI` 枚举：`openai-completions` / `openai-responses` / `anthropic-messages` / `google-generative-ai` |
| `base_url` | 网关地址，写进 route 的 `baseURL` |
| `models` | 该 provider 下的 `DSHModel` 列表，至少一个 |
| `api_key` | 可选的部署级默认凭据；每个 provider 使用独立 env 变量，不出现在 `repr`；每轮 `DSHRunModel.api_key` 会覆盖它 |
| `headers` | 可选的静态请求头；不要把凭据放这里，使用 `api_key` |

`DSHModel` 的字段：

| 字段 | 作用 |
|---|---|
| `id` | 模型 id，例如 `id="deepseek-chat"`；写入 route `models[].id` 和 `selection.model` |
| `max_tokens` | 可选的输出 token 默认上限，写入 route `models[].maxTokens` |
| `reasoning_effort` | 可选的推理强度，选择模型时发给 DSH 的 `reasoningEffort`；回调没有显式设置时按最终选中的模型从目录解析，回调显式设置优先 |
| `default` | 是否作为默认模型；只有一个 `DSHModel` 时自动作为默认模型（不修改 `default` 字段），有多个时必须且只能有一个为 `True` |

`DSHConfig.env` 先应用，框架生成的 provider 凭据环境变量后覆盖；其他变量原样传给 DSH 子进程。

一个完整例子：

```python
DSHConfig(
    profile="my-agent",
    dsh_home="/data/dsh-home",
    runtime_cwd="/workspace/shared",
    env={"HTTP_PROXY": "http://proxy:8080"},
    model=DSHModelProvider(
        provider="team-gateway",
        api=DSHProviderAPI.OPENAI_COMPLETIONS,
        base_url="https://gateway.example/v1",
        models=[
            DSHModel(id="deepseek-chat", default=True),
            DSHModel(id="deepseek-reasoner", reasoning_effort="high"),
        ],
        api_key=os.environ["GATEWAY_API_KEY"],
    ),
)
```

`dsh_home` 的目录结构：

```text
/data/dsh-home/                    ← DSHConfig.dsh_home
├── profiles/
│   └── my-agent/                  ← DSHConfig.profile="my-agent"
│       ├── package.json           # bundle 列表
│       ├── cordis.yml             # profile 的插件组合
│       └── cordis.patch.yml       # 业务自己的 patch / 插件
├── attachments/                   # DSH runtime 写入的图片/文件附件
└── storages/                      # DSH runtime 的派生缓存（例如会话标题）
```

- `profiles/<name>/` 是用户主要编辑的目录。
- `attachments/`、`storages/` 由 DSH runtime 自己维护，不需要手工改，也不建议提交到 git。
- 一般把整个 `dsh-home/` 加进 `.gitignore`。

`runtime_cwd` 和 `DSHRunInput.cwd` 的区别：

- `runtime_cwd`：所有新会话的默认 cwd。
- `DSHRunInput.cwd`：在 `custom_dsh_input` 里按用户或请求覆盖；只对新建会话生效。
- `cwd` 必须是已存在的绝对路径。

`model=None` 时不生成 route，由 DSH profile 管理模型配置。用户自己维护 profile 时，需要在 `cordis.patch.yml` 里同时配置 `llm-pi-ai` provider 和 `agent-default-model`；只配了 provider 没配 `agent-default-model` 时，DSH 会继续使用 base profile 的默认值（默认是 `deepseek-official/deepseek-flash`），能否调用成功取决于该默认 route 是否可用。`DSHConfig.model=None` 时框架不校验 `DSHRunInput.model`，有值就直接透传给 DSH；需要框架生成默认模型并校验 `DSHRunInput.model` 的 provider/model 目录时，配置 `DSHModelProvider`。

`DSHConfig.model` 应在 `DSHAgent.init()` 启动 DSH 进程前配置好，框架会在初始化时据此生成 `llm-pi-ai` route；运行中修改 `DSHConfig.model` 不是支持的用法，DSH 子进程的 route 不会更新，需要变更模型列表时重启进程生效。DSH 的 `llm-pi-ai` route set 在 adapter 注册时确定，动态增删 provider/model 需要重新注册或重启 `llm-pi-ai` adapter，期间模型解析会返回 `NO_ADAPTER`，实测有约 1.5 秒的暂停窗口，服务进程不能接受这种中断，所以模型列表按启动前配置固定。

**单轮定制：custom_dsh_input。**

`custom_dsh_input` 是每轮开始前的可选回调，用来按用户或按请求调整这一轮的运行参数。常见用法是给每个用户设置独立 workspace。

```python
import json
from dataclasses import asdict
from dataclasses import dataclass

from trpc_agent_sdk.context import InvocationContext
from trpc_agent_sdk.plugins.dsh import DSHRunInput


@dataclass
class TenantContext:
    tenant_id: str
    trace_id: str


async def custom_dsh_input(
    ctx: InvocationContext,
    run_input: DSHRunInput,
) -> None:
    # 按 user 隔离；要按 session 隔离就把 user_id 换成 session.id
    cwd = WORKSPACE_ROOT / ctx.user_id
    cwd.mkdir(parents=True, exist_ok=True)
    run_input.cwd = str(cwd)

    # 业务对象先序列化成 JSON 字符串；插件侧再 JSON.parse
    tenant = TenantContext(tenant_id=ctx.user_id, trace_id=ctx.invocation_id)
    run_input.meta["tenant"] = json.dumps(asdict(tenant), ensure_ascii=False)


agent = DSHAgent(
    name="my_agent",
    dsh_conf=DSHConfig(
        profile="my-agent",
        dsh_home="dsh-home",
        model=DSHModelProvider(
            provider="team-gateway",
            api=DSHProviderAPI.OPENAI_COMPLETIONS,
            base_url="https://gateway.example/v1",
            models=[DSHModel(id="deepseek-chat")],
        ),
    ),
    custom_dsh_input=custom_dsh_input,
)
```

`run_input.meta` 是 `dict[str, Any]`；如果值是业务对象，先 `json.dumps` 成字符串放进 `meta`，插件里再 `JSON.parse` 取出来。回调直接原地改 `run_input`，不需要返回值；框架始终发送自己构造的那个对象，返回新的 `DSHRunInput` 不支持，会抛 `TypeError`。回调拿到 `run_input` 时，text、inline_data 和 base64 data URI 已经完成转换；默认转换跳过的 `file_data` 会打 warning，如果还需要这个附件，回调可以从 `ctx.user_content` 里读出原始 part，自己往 `run_input.content_blocks` 里 append 一个 block。

`run_input` 是 `DSHRunInput`，可以按需修改这些字段：

| 字段 | 作用 | 常见场景 |
|---|---|---|
| `session_id` | DSH 会话 id | 一般不用改；改的话要保证和 JSONL header 的 `id` 一致 |
| `content_blocks` | 本轮发给 DSH 的内容块 | 追加已有的 attachment，或补回默认转换跳过的 `file_data` |
| `cwd` | 新会话的工作目录 | 按 user / 租户隔离 workspace；只对首轮生效 |
| `jsonl` | 会话快照 | `custom_persistent=False` 时默认已从 state 填好；首轮是空字符串，后续轮是上一轮快照，业务要接管时直接赋值。快照 header 里带 DSH session format version，JS 后端会拿它和 `SESSION_FORMAT_VERSION` 校验。`custom_persistent=True` 时始终是 `None`，不允许赋值 |
| `meta` | 透传给业务插件的元数据 | 业务对象先 `json.dumps` 成字符串，JS 插件里 `JSON.parse` |
| `model` | 本轮的 `DSHRunModel(provider, model, reasoning_effort, api_key)` | 配置了 `DSHConfig.model` 时默认填好默认模型的 `provider` / `model`，`reasoning_effort` 在回调后按最终选中模型的目录条目解析；`DSHConfig.model=None` 时默认为 `None`；可以修改 `run_input.model.provider` / `model` / `reasoning_effort` / `api_key`，或整体替换成新的 `DSHRunModel`。值为 `None` 表示本轮使用 runtime 默认模型（配置的默认模型或 profile 的 `agent-default-model`），不会沿用上一轮 session 里切过的模型；每轮 `api_key` 需要配置 `DSHConfig.model` |

框架会自动处理 `Content` 里的内容，用户通常只需要关心哪些 part 能直接用：

| Content part | 用户需要做什么 |
|---|---|
| `Part.text` | 不用处理 |
| `Part.inline_data`（图片/文件） | 不用处理；框架会自动处理图片/文件的传递和存储 |
| `Part.file_data`（URI） | 只支持 `data:<mime>;base64,<payload>` 这一种格式，会自动解码成 content block；其他 URI、格式不对、base64 解不开、MIME 冲突、payload 为空都会 warning 并跳过这个 part，`custom_dsh_input` 可以自行补 block |

`file_data` 的默认转换失败不会中断本轮：同一条消息里的 text / inline_data 照常发送，只有出问题的那个 `file_data` part 被跳过。如果整条消息最后没有剩下任何 block，`_validate_content_blocks` 仍会按空内容报错。

**在 profile 里开发插件。**

用户可以直接在 profile 目录里加自己的 DSH 插件。下面这个 policy 插件从 `trpcRequestContext` 读取 `custom_dsh_input` 写入的 `meta`，反序列化后做 tenant 校验：

```text
$DSH_HOME/profiles/my-agent/
├── cordis.patch.yml
└── plugins/
    └── tenant-policy.js
```

```yaml
# cordis.patch.yml
- insert:
    - id: tenant-policy
      name: './plugins/tenant-policy.js'
```

```js
// plugins/tenant-policy.js
export const name = 'tenant-policy'
export const inject = ['tools', 'trpcRequestContext']

export function apply(ctx) {
  ctx.on('tools/pre-execute', (exec) => {
    const sessionId = String(exec.agent?.session.id ?? '')

    // 按 sessionId 从 side store 取出本轮 meta
    const meta = ctx.get('trpcRequestContext')?.get(sessionId)?.meta

    // meta.tenant 是 Python 侧 json.dumps 的字符串，这里反序列化
    const tenant = JSON.parse(meta?.tenant ?? '{}')

    if (tenant.tenant_id !== 'tenant-a') {
      return { kind: 'deny', reason: 'tenant mismatch' }
    }
    return { kind: 'allow' }
  })
}
```

更多实现细节见 `### trpc-request-context`。

**启动、运行和退出。**

```python
import asyncio

from trpc_agent_sdk.plugins.dsh import DSHAgent
from trpc_agent_sdk.plugins.dsh import DSHConfig
from trpc_agent_sdk.plugins.dsh import DSHModel
from trpc_agent_sdk.plugins.dsh import DSHModelProvider
from trpc_agent_sdk.plugins.dsh import DSHProviderAPI
from trpc_agent_sdk.configs import RunConfig
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.sessions import InMemorySessionService
from trpc_agent_sdk.types import Content
from trpc_agent_sdk.types import Part


async def main():
    agent = DSHAgent(
        name="my_agent",
        dsh_conf=DSHConfig(
            profile="my-agent",
            dsh_home="dsh-home",
            model=DSHModelProvider(
                provider="team-gateway",
                api=DSHProviderAPI.OPENAI_COMPLETIONS,
                base_url="https://gateway.example/v1",
                models=[DSHModel(id="deepseek-chat")],
                api_key="...",
            ),
        ),
    )

    # 进程启动：拉起 dsh、完成 initialize
    await agent.init()
    try:
        runner = Runner(
            app_name="demo",
            agent=agent,
            session_service=InMemorySessionService(),
        )

        async for event in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=Content(parts=[Part(text="读一下 README 并总结")]),
            run_config=RunConfig(
                custom_data={
                    "tenant_id": "tenant-a",
                    "trace_id": "trace-123",
                },
            ),
        ):
            print(event)
    finally:
        # 进程退出：shutdown、回收 dsh 子进程
        await agent.destroy()


asyncio.run(main())
```

`init()` / `destroy()` 是应用生命周期调用：应用启动时 `init()`，退出前 `destroy()`，不要在每个 `run_async` 里反复调用；顺序重复调用是 no-op，并发调用不支持，需要并发时由应用自己串行化。一个 DSHAgent 对应一个 DSHRuntime 和一个 dsh 子进程。

`runner.run_async()` 拿到的就是普通的 tRPC-Agent Event；DSHAgent 已经把 DSH 的 `session.assistant.delta` / `session.event` / `session.status` 转换过了。

### 2.3 JSONL 持久化模式

`DSHAgent` 提供 `custom_persistent: bool = False`，决定 DSH 会话 JSONL 由谁持久化。

| 取值 | 谁持久化 | 框架行为 |
|---|---|---|
| `False`（默认） | 框架 | 从 `Session.state["_trpc_dsh_session"]` 读 JSONL，随 `session/trpc-prompt` 传给 DSH；每轮结束调 `session/trpc-jsonl` 取回 JSONL 写回 |
| `True` | 用户 profile 里的 Node.js 插件 | 不读、不写 `Session.state`；prompt 不带 `jsonl`；不调 `session/trpc-jsonl` |

```text
custom_persistent=False（默认，框架托管）
┌─────────────────────┐      jsonl       ┌─────────────────────┐   seed/resume   ┌──────────────┐
│ SessionService      │◄────────────────►│ DSHAgent / Runtime  │◄───────────────►│ DSH AgentLoop│
│ Session.state       │   jsonl 写回     │ trpc-session-backend│                 │              │
└─────────────────────┘                  └─────────────────────┘                 └──────────────┘

custom_persistent=True（用户自管）
┌──────────────────────────────┐                        ┌──────────────┐
│ 用户 profile 里的 Node.js    │   SessionPersistence   │ DSH AgentLoop│
│ 插件（磁盘 / DB / 对象存储） │◄──────────────────────►│              │
└──────────────────────────────┘                        └──────────────┘
              ▲
              │ 框架只发 contentBlocks / cwd / meta
              │ 不传 jsonl，不调 trpc-jsonl，不写 Session.state
              │
        DSHAgent / Runtime
```

**用户自管模式的要求。**

- profile 里必须提供一个 `SessionPersistence` provider；可以自己实现，也可以直接使用官方的 `session-persistence-jsonl`。
- 存储键是 DSH session id：框架用 `session_key(app_name, user_id, session_id)` 生成，跨轮稳定。
- 插件负责 `create/open/read/append/flush/stat/list`，跨进程、跨实例的持久化都由插件决定。
- 如果自己提供 `SessionPersistence`，要在 profile 里 disable 官方 `session-persistence-jsonl`，避免两个 provider 冲突。
- 框架仍然提供 `session.assistant.delta`、`session.event`、`session.status` 和 `meta` 通道。
- 参考实现是包里的 `plugins/trpc-session-backend.mjs`（内存 Map），把它换成磁盘 / DB / 对象存储即可。

`custom_persistent=True` 时，`DSHRunInput.jsonl` 始终是 `None`，`custom_dsh_input` 不应设置这个字段；设置了会抛 `ValueError`。

### 2.4 代码组织与公开 API

DSH 适配层放在 `trpc_agent_sdk/plugins/dsh`，和 `server` 下的通用服务分开：

```text
trpc_agent_sdk/
├── plugins/
│   ├── __init__.py                  # 空壳，不 import dsh
│   └── dsh/
│       ├── __init__.py              # 唯一公开入口
│       ├── _agent.py                # DSHAgent / _EventConverter
│       ├── _config.py               # DSHConfig / DSHModelProvider / DSHModel / DSHProviderAPI
│       ├── _protocol.py             # handler 常量 / DSHRunInput / Frame
│       ├── _runtime.py              # DSHRuntime
│       ├── _client.py               # DshClient
│       └── dsh_plugins/             # 运行时注入 profile 的 JS 插件
│           ├── trpc-jsonrpc-server.mjs
│           ├── trpc-session-backend.mjs
│           └── trpc-request-context.mjs
```

对用户只暴露以下符号：

| 符号 | 用途 |
|---|---|
| `DSHAgent` | Agent 本体，负责 `init()` / `destroy()` / `run_async()` |
| `DSHConfig` | DSH 启动、workspace、provider/model 目录和默认选择 |
| `DSHModelProvider` | 一条 provider route：route key、协议枚举、网关、模型列表、默认凭据 |
| `DSHModel` | provider 下的一个模型条目：`id` / `max_tokens` / `reasoning_effort` / `default` |
| `DSHProviderAPI` | `llm-pi-ai` 协议枚举 |
| `DSHRunModel` | 每轮传给 DSH 的 `provider` / `model` / `reasoning_effort` 选择，可选 `api_key` 覆盖本轮认证凭据 |
| `DSHRunInput` | 每轮 `session/trpc-prompt` 的请求对象，`custom_dsh_input` 的入参 |

`DSHRuntime`、`DshClient`、`Frame` 都是内部实现，不放进 `__all__`。`TRPC_DSH_SESSION_KEY` 只是
`Session.state` 里的内部键，也不从包入口导出；用户需要检查快照时直接读
`Session.state["_trpc_dsh_session"]`。

`_protocol.py` 同时集中定义 JSON-RPC 的 handler 常量和通知名：`INITIALIZE_HANDLER`、`TRPC_PROMPT_HANDLER`、`TRPC_CANCEL_HANDLER`、`TRPC_STEER_HANDLER`、`TRPC_JSONL_HANDLER`，以及 `ASSISTANT_DELTA_METHOD`、`SESSION_EVENT_METHOD`、`SESSION_STATUS_METHOD`。`_client.py` / `_runtime.py` 从 `._protocol` import，不再散落字符串字面量。

JS 插件通过 `Path(__file__).parent / "dsh_plugins"` 定位，`DSHRuntime.init()` 把它们复制到
profile 下的临时目录，再通过 `framework.patch.yml` 注入；打包时要确保 `.mjs` 跟着
wheel 一起发布。

## 3. 设计细节

### DSHAgent

DSHAgent 把一次 tRPC invocation 转成一轮 DSH run，再把 DSH 的输出转成 tRPC Event。它只做编排，协议细节在 `DSHRuntime`。

```python
class DSHAgent(BaseAgent):
    name: str
    description: str
    dsh_conf: DSHConfig                  # 框架层配置，SDK 细节不暴露
    custom_persistent: bool = False      # True: 用户插件负责 JSONL；False: 框架托管
    custom_dsh_input: Callable[
        [InvocationContext, DSHRunInput],
        Awaitable[None],
    ] | None
    _runtime: DSHRuntime | None

    def __init__(
        self,
        name: str,
        dsh_conf: DSHConfig,
        *,
        description: str = '',
        custom_persistent: bool = False,
        custom_dsh_input: Callable[
            [InvocationContext, DSHRunInput],
            Awaitable[None],
        ] | None = None,
    ) -> None:
        super().__init__(name=name, description=description,
                         dsh_conf=dsh_conf,
                         custom_persistent=custom_persistent,
                         custom_dsh_input=custom_dsh_input)
        self._runtime: DSHRuntime | None = None

    async def init(self) -> None:
        # 首次 init 时创建 DSHRuntime，再拉起 dsh 子进程、完成 initialize 握手。
        # 模型来自 DSHConfig.model；为 None 时由 DSH profile 决定。
        if self._runtime is None:
            self._runtime = DSHRuntime(
                self.dsh_conf, custom_persistent=self.custom_persistent)
        await self._runtime.init()

    async def destroy(self) -> None:
        # shutdown，回收子进程，并清空 runtime
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            await runtime.destroy()

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        runtime = self._runtime
        if runtime is None:
            raise RuntimeError("DSHAgent is not initialized; call init() first")

        run_input = await self._prepare_run(ctx)
        converter = _EventConverter(
            invocation_id=ctx.invocation_id,
            author=self.name,
            branch=ctx.branch,
        )

        try:
            async for frame in runtime.run(run_input):
                event = converter.convert(frame)
                if event is not None:
                    yield event  # delta / event -> tRPC Event
        except Exception:
            # Turn errors still persist the snapshot before the exception escapes.
            state_event = await self._final_state_event(ctx, runtime, run_input.session_id)
            if state_event is not None:
                yield state_event
            raise

        state_event = await self._final_state_event(ctx, runtime, run_input.session_id)
        if state_event is not None:
            yield state_event

    async def _final_state_event(
        self,
        ctx: InvocationContext,
        runtime: DSHRuntime,
        session_id: str,
    ) -> Event | None:
        if self.custom_persistent:
            return None
        try:
            jsonl = await runtime.get_jsonl(session_id)
        except Exception:
            # Log and give up; the original turn error must not be masked.
            return None
        state_event = Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            branch=ctx.branch,
            visible=False,
            partial=False,
        )
        state_event.actions.state_delta[TRPC_DSH_SESSION_KEY] = jsonl
        return state_event

    async def _prepare_run(self, ctx: InvocationContext) -> DSHRunInput:
        if self.custom_persistent:
            jsonl = None
        else:
            raw = ctx.session.state.get(TRPC_DSH_SESSION_KEY)
            jsonl = raw if isinstance(raw, str) else ""

        default_model = self.dsh_conf.default_model()
        if default_model is not None:
            # reasoning_effort 留到回调后按最终选中模型解析。
            default_model = DSHRunModel(provider=default_model.provider, model=default_model.model)

        run_input = DSHRunInput(
            session_id=session_key(ctx.app_name, ctx.user_id, ctx.session.id),
            content_blocks=self._default_content_blocks(ctx.user_content),
            # _run_async_impl has already validated _runtime.
            cwd=str(self._runtime.runtime_cwd),
            jsonl=jsonl,
            meta=dict(ctx.run_config.custom_data) if ctx.run_config else {},
            model=default_model,
        )
        if self.custom_dsh_input is not None:
            built = await self.custom_dsh_input(ctx, run_input)
            if built is not None and built is not run_input:
                raise TypeError("custom_dsh_input must modify run_input in place")
        if self.custom_persistent and run_input.jsonl is not None:
            raise ValueError("custom_dsh_input must not set jsonl when custom_persistent=True")
        self._validate_run_input(run_input)
        if run_input.model is not None:
            self._resolve_reasoning_effort(run_input.model)
        return run_input
```

`init()` / `destroy()` 是应用生命周期，不是每轮调用。`_run_async_impl` 只做编排：先 `ctx.raise_if_cancelled()` 做入口检查，再 `_prepare_run()` 构造本轮 `DSHRunInput`，再创建本轮专属的 `_EventConverter`，把 runtime 产出的 `Frame` 转成 tRPC Event；每收到一个 frame 检查一次 `ctx.get_cancel_event()`，置位就发 `session/trpc-cancel`（见下面「取消」），同一个检查点上也调 `ctx.consume_steering()`，有内容就发 `session/trpc-steer`（见下面「Steering」）。`custom_persistent=False` 时，正常完成或 `runtime.run()` 抛错后调 `session/trpc-jsonl` 取回最终 JSONL，放进不可见 Event 的 `actions.state_delta`，由 Runner 写回 `Session.state`；调用方提前停止消费或任务取消时，Runner 已经退栈，不会继续消费新的 Event，这两种场景不在当前支持范围。`custom_persistent=True` 时不读也不写 `Session.state`，prompt 不带 `jsonl`，结束后也不调 `get_jsonl()`。`DSHRunInput` 本身就是 `session/trpc-prompt` 的请求对象，不再额外定义 `TrpcPromptRequest`。

`_prepare_run()` 负责默认值和校验：托管模式从 `Session.state[TRPC_DSH_SESSION_KEY]` 读上一轮快照，首轮没有这个 key 时按空串处理；用户自管模式始终把 `jsonl` 置为 `None`。`content_blocks` 的默认转换支持 text、inline_data 和 base64 data URI；不支持的 `file_data` 只打 warning 并跳过该 part，不中断本轮。构造完 `DSHRunInput` 后交给可选的 `custom_dsh_input`，最后统一校验 `session_id`、`content_blocks`、`jsonl`、`cwd`、`meta`、`model`；`DSHConfig.model` 有配置时还会校验 `model` 的 provider/model id 是否在配置目录中。`to_params()` 只做字段映射，不再承担校验。

**取消。**

DSH 自带 per-session 的取消原语 `agent.cancel(cause, options?)`：清空 inbox（不带 `keepInbox`，否则被中断的消息会留在 inbox 里把 agent 重新唤醒）、abort 当前 phase 的 `AbortController`。LLM 流式和 tool 执行拿到的是同一个 signal，被打断的半个 assistant message 以 `interrupted: true` 落盘，`turn()` 的 `finally` 追加 `turn/end { reason: { kind: 'aborted', reason: cause } }`，随后 agent 回到 idle 并发出 `agent/status idle`。`cancel()` 同步返回，结算信号就是 `agent/status idle`——正好是 server 已经在转发、Python 已经在等的那个通知，所以协议只新增一个 `session/trpc-cancel`，不新增通知。

Python 侧不另起 task 盯取消信号，跟框架自带 Agent 一样按检查点轮询：`_run_async_impl` 每收到一个 frame 看一眼 `cancel_event.is_set()`，置位就发一次 `session/trpc-cancel`，之后什么都不做，等 `async for` 自然跑到 idle。循环结束后不再检查取消信号；这时才到的 cancel 按正常完成处理。

```text
DSHAgent._run_async_impl                     DSHRuntime            dsh server
        │                                        │                     │
  raise_if_cancelled()                           │                     │
  _prepare_run / get_cancel_event()              │                     │
        │                                        │                     │
        ├── async for frame in run() ───────────►│── trpc-prompt ─────►│
        │◄── frame ──────────────────────────────│◄── notifications ───│
        │    yield event                         │                     │
        │    cancel_event.is_set() ?             │                     │
        │      └─ 是 ── cancel(sid) ────────────►│── trpc-cancel ─────►│ agent.cancel({kind:'user'})
        │                （只发一次）              │◄── { accepted } ────│
        │                                        │◄── turn/end aborted │
        │◄── frame ──────────────────────────────│◄── status idle ─────│
        │    for 结束                             │                     │
        ├── get_jsonl(sid) ─────────────────────►│── trpc-jsonl ──────►│
        │◄── jsonl ──────────────────────────────│◄── { jsonl } ───────│
        │    yield 不可见 state event             │                     │
        └── cancelled → raise RunCancelledException                    │
```

- 取消后不立刻抛异常：partial 文本还能继续给到调用方，`turn/end aborted` 和已经执行的 tool call / result 才能进快照。`RunCancelledException` 是 `Exception` 子类，落快照的逻辑和 turn error 那条 `except Exception` 路径一样，收尾只是多一次 `if cancelled: raise`。
- 落库语义是保留被取消的这一轮：tool 已经真的改了工作区，丢掉事件会让 DSH 历史和磁盘状态对不上；下一轮 resume 上去，模型能看到自己做到一半被打断。tRPC 侧的 cancel marker 和 `AgentCancelledEvent` 由 Runner 负责。
- 轮询的代价是取消要等下一个 frame 才送达：

| cancel 到达的时机 | 实际行为 |
|---|---|
| 流式输出中 | 下一个 frame 到达时发 cancel，基本无感 |
| 工具执行期间（没有 frame） | 工具跑完、`tool/result` 到达时才发 cancel，工具不会被 abort——和 `LlmAgent`「工具调用结束后」检查点一致 |
| turn 已经在 DSH 侧结束（idle 之后，或 Python 还在处理前面的 frame） | 发一次 cancel 确认；`accepted: false` 表示 run 已结算，按正常完成收尾：照常取 JSONL、落快照 |
| 入口检查之后、第一个 frame 之前 | 这一轮跑出第一个 frame 时才发 cancel |

- 如果 cancel 已经发出，但 DSH 的 `turn/end` 是 `kind: 'error'`（provider 错误和 abort 竞争），`DSHRuntime.run()` 会抛 `RuntimeError`；这时按 turn error 收尾，不抛 `RunCancelledException`，也不产生 `AgentCancelledEvent`。
- `Runner.cancel_run_async()` 的 `timeout` 默认 1s，而 DSH 取消要等下一个 frame、idle 和取 JSONL，通常超过 1s，所以它会返回 `False`；这不代表取消失败，以 `AgentCancelledEvent` 为准。反过来，`cancel_run_async()` 返回 True 也只代表 cleanup 完成：如果 cancel 在最后一个检查点之后才到，这一轮会正常完成，不会有 `AgentCancelledEvent`。
- `session/trpc-cancel` 是本地同步调用，`agent.cancel()` 没有异步失败路径；响应里的 `accepted` 是判断 run 是否还在的唯一信号：`true` 才把这一轮标记为取消，`false` 表示 run 已结算，按正常完成收尾；请求失败只 log，也按正常完成收尾。DSH 进程卡死属于系统异常，由上层退出/重启处理，插件不额外加 cancel 超时或恢复逻辑。
- `asyncio.CancelledError` / `GeneratorExit`（`task.cancel()`、客户端断连、调用方 `break`）不在支持范围：generator 已经关闭，yield 不出去，也不会再检查取消信号，DSH 那一轮会在子进程里跑完。
- `custom_persistent=True` 时取消流程相同，只是结尾不取 JSONL，`handle.dispose()` 会 close 用户的 persistence handle。

**Steering。**

DSH 的插话原语是 `agent.steer(message)`，等价于 `send(message, "next-step", true)`：消息进 inbox 的 next-step 队列，不打断正在跑的 step。turn loop 在每个 step 开头 claim inbox（`next-turn` 优先，其次 `next-step`），claim 到的消息作为 `user/message` 追加进事件流，下一次模型请求就能看到。一个 step 跑完本来该结束 turn 时，只要 next-step 队列非空，DSH 就不走 turn-stopping，而是再开一个 step——所以即使模型打算在这一步收尾，也会为插话再跑一步，turn 仍然以 `turn/end completed` 正常收尾。`preStep` 里 claim 是第一句同步代码，step 一旦开始就没有机会再往这次模型请求里塞消息，`agent.inject()` 也只是不进 wakeup 的同一个 next-step 队列。

Python 侧跟取消共用同一个检查点，不另起 task：`_run_async_impl` 每收到一个 frame 调一次 `ctx.consume_steering()`（队列里攒下的消息会合并成一条 `Content`），拿到内容就 `mark_steering_content()` 打上框架的 steering marker，转成 content blocks 发 `session/trpc-steer`；server 调 `agent.steer()` 并同步回 `{ accepted }`。DSH 收下之后，agent 再 yield 一条 `author="user"`、`visible=False` 的 steering Event，Runner 把它落进 session，客户端事件流里看不到。

```text
DSHAgent._run_async_impl                     DSHRuntime            dsh server
        │                                        │                     │
        ├── async for frame in run() ───────────►│── trpc-prompt ─────►│
        │◄── frame ──────────────────────────────│◄── notifications ───│
        │    yield event                         │                     │
        │    consume_steering()                  │                     │
        │      └─ 有内容 ── steer(sid, blocks) ─►│── trpc-steer ──────►│ agent.steer(msg)
        │                                        │◄── { accepted } ────│
        │    yield 不可见 steering event          │                     │
        │◄── frame ──────────────────────────────│◄── user/message ────│ 下一个 step claim
        │◄── frame ──────────────────────────────│◄── notifications ───│
        │    for 结束                             │◄── status idle ─────│
        └── get_jsonl(sid) → 落快照               │                     │
```

| steering 进队列的时机 | 实际行为 |
|---|---|
| 流式输出中 | 下一个 frame 到达时发出；当前 step 写完后 DSH 再开一个 step，模型按新指令回答 |
| 工具调用事件之后、工具返回之前 | `tool/call` 这个 frame 的检查点就发出，工具还在跑；DSH 在下一个 step 开头 claim，工具结果和插话进同一个模型请求 |
| 工具返回之后 | `tool/result` 这个 frame 的检查点发出，DSH 那时已经开了下一个 step 并 claim 过空队列，插话由再下一个 step 带上，模型会先基于工具结果回答一次 |
| turn 已结束（收到 `status idle`） | 不消费队列，消息留在 Runner 的队列里随 run 结束丢弃，不会发给 DSH |
| cancel 已置位 | cancel 优先：不再消费队列，steering 留在 Runner 的队列里随 run 结束丢弃 |
| server 回 `{ accepted: false }` 或请求失败 | 只打 warning，不落 tRPC steering Event——模型没看到的内容不进 session |
| 内容转不出 content blocks | 同上，只打 warning |

- Runner 直接透传 agent 的事件（`async for event in agent.run_async(ctx)`，中间没有缓冲 task），消费方循环体跑完才向 agent 要下一个事件，`DSHAgent` 这才会恢复执行 `yield` 后面的检查点。所以消费方在循环体里 `await send_steering()` 的话，消息一定先于这个 frame 的检查点进队列；示例都是这种 inline 写法，插话因此在工具执行期间就送达。从另一个 task 发、或者等 `tool/result` 事件之后才发，就落在「工具返回之后」那一行。

- 发给 DSH 的内容和落在 tRPC session 里的是同一份带 marker 的内容（`[USER STEERING …]`），模型能区分这是运行中追加的输入，下一轮 resume 也还在 DSH 历史里。
- 插话不改变本轮的收尾路径：正常跑完就落快照、正常返回，不抛异常。
- `custom_persistent=True` 时流程相同，steering 一样进 DSH 的 `user/message`，只是结尾不取 JSONL。

**Telemetry。**

DSH 自己跑模型调用和工具，框架没法像 `LlmAgent` 那样在 `_llm_processor` / `_tools_processor` 里埋点，但它把每一步都作为 `session.event` 发了出来，`_EventConverter` 又会把关键的几种转成 tRPC Event。所以直接复用生态 Agent 的那套 reporter：`CustomTraceReporter` 负责 `call_llm` / `execute_tool` span，`CustomMetricsReporter` 负责 `gen_ai.*` 指标；每转出一条 Event 就喂给它们，不另写一套。

```text
invocation                                  ← Runner
└── agent_run [dsh_agent]                   ← BaseAgent
    ├── call_llm                            ← CustomTraceReporter
    └── execute_tool get_weather_report     ← CustomTraceReporter

DSHRuntime.run()                DSHAgent                 _EventConverter
  │  frame                         │                          │
  ├───────────────────────────────►│                          │
  │                                ├── convert(frame) ───────►│──► Event（挂 usage）
  │                                ├── trace_reporter.trace_event(ctx, event)
  │                                ├── metrics_reporter.report_event(ctx, event)
  │                                └── yield event
```

- `assistant/message` 的 `usage` 在 `_protocol.EventFrame.usage_metadata()` 里归一化成 `GenerateContentResponseUsageMetadata`（cache token 折回 prompt，和 `_anthropic_model._build_usage_metadata` 同一套），再挂到 Event 上。`CustomMetricsReporter` 直接读 Event 的 `usage_metadata` 出 token histogram，`BaseAgent` 也靠它汇总 `invoke_agent` 的 token。
- 每个 `assistant/message` 都产一个带 usage 的 Event，纯 tool-call 的响应也一样（tool-call block 变成同一个 Event 里的 `FunctionCall` part），token 汇总不漏，形状和 `LlmAgent` 的一次模型响应一致。
- `assistant/message.interrupted` 会挂到 Event 的 `interrupted` 字段。
- 带 `FunctionCall` 的 Event 在 `CustomTraceReporter` 里走工具配对分支，不记 `call_llm` span——这和 `LlmAgent` 一致，`call_llm` span 只覆盖纯文本收尾的那次模型调用；指标不受影响，每次模型响应都记一条。
- 工具执行失败（`tool/result.message.isError`）只在 `FunctionResponse.response` 里留 `is_error`，Event 本身没有 `error_code`，CustomReporter 不认这个字段，`execute_tool` 的 span/指标不会标 `error.type`。
- 流式取消的 `assistant/message` 会被 `CustomTraceReporter` 当普通响应，`call_llm` span 不标 error；agent/invocation span 仍然会因为 `RunCancelledException` 标 error。
- span 的 model 是 `dsh:{agent_name}`，时长接近 0，和 `ClaudeAgent` / `RemoteA2AAgent` 的 CustomReporter 行为一致；真实时长、TTFT、token 看指标。
- `CustomTraceReporter._create_synthetic_llm_response` 补传 `usage_metadata`，`call_llm` span 的 `gen_ai.usage.*` 属性也能出来；这个改动对 Claude/A2A 同样生效。
- 没配 OTel provider 时 tracer/meter 是 no-op，和别的 Agent 一样默认常开，不加用户开关。

`_EventConverter` 和 `DSHAgent` 放在同一个 `_agent.py` 里，位置在 `DSHAgent` 之后。每轮 invocation 创建一个实例，持有 `invocation_id` / `author` / `branch` 和 `callId → tool name` 的映射。`assistant/message` 是模型的完整响应：text、reasoning、tool-call block 都转成同一个 Event 的 part，usage 也挂在这个 Event 上，形状对齐 `LlmAgent` 的终结 Event；tool-call block 顺便写入映射。`tool/call` 是执行侧的通知，不产 Event；`tool/result` 后到，按 `callId` 查名字并产出 `FunctionResponse` Event。映射不能挂到 `DSHAgent` 上——agent 跨 invocation 复用，并发 run 会互相污染。

```python
class _EventConverter:
    """Convert DSH frames into tRPC events for one invocation."""

    def __init__(
        self,
        *,
        invocation_id: str,
        author: str,
        branch: str | None,
    ) -> None:
        self._invocation_id = invocation_id
        self._author = author
        self._branch = branch
        self._call_names: dict[str, str] = {}

    def convert(self, frame: Frame) -> Event | None:
        if isinstance(frame, DeltaFrame):
            return Event(
                invocation_id=self._invocation_id,
                author=self._author,
                branch=self._branch,
                content=Content(role="model", parts=[
                    Part(text=frame.text, thought=frame.kind == "reasoning")
                ]),
                partial=True,
            )
        if isinstance(frame, EventFrame):
            return self._session_event(frame)
        return None

    def _session_event(self, frame: EventFrame) -> Event | None:
        if frame.event_type == "assistant/message":
            return self._assistant_message_event(frame)
        if frame.event_type == "tool/result":
            part = self._tool_result_part(frame.data)  # reads _call_names[callId]
            ...
            return Event(
                invocation_id=self._invocation_id,
                author=self._author,
                branch=self._branch,
                content=Content(role="model", parts=[part]),
                partial=False,
            )
        return None

    def _assistant_message_event(self, frame: EventFrame) -> Event | None:
        parts: list[Part] = []
        for block in message["content"]:
            if block["type"] == "text":
                parts.append(Part(text=block["text"]))
            elif block["type"] == "reasoning":
                parts.append(Part(text=block["text"], thought=True))
            elif block["type"] == "tool-call":
                part = self._tool_call_part(block)      # writes _call_names[callId]
                if part is not None:
                    parts.append(part)
        if not parts:
            return None
        return Event(
            invocation_id=self._invocation_id,
            author=self._author,
            branch=self._branch,
            content=Content(role="model", parts=parts),
            partial=False,
            usage_metadata=frame.usage_metadata(),
            interrupted=True if frame.data.get("interrupted") is True else None,
        )
```

**整体架构。**

```text
┌──────────────────────────┐      ┌────────────────────────────────────────────┐      ┌────────────────────────────────────────────────────────────────────┐
│ DSH Profile              │      │ DSHRuntime (Python)                        │      │ DSHProcess                                                         │
│                          │      │                                            │      │              ┌────────────────────────────────┐                    │
│ profiles/<name>/         │      │                                            │      │              │ sdk-jsonrpc-server             │                    │
│ ├── package.json         │      │                                            │      │              │ DSH 官方插件                   │                    │
│ │   dsh.profile.bundles  │      │                                            │      │              └────────────────────────────────┘                    │
│ │   ├── DSH 官方插件     │      │                                            │      │                               ▼ 扩展                               │
│ │   └── 用户插件         │      │                                            │      │     ┌────────────────────────────────────────────────────┐         │
│ ├── cordis.patch.yml     │ 读取 │ ┌────────────────────────────────────────┐ │      │     │ trpc-jsonrpc-server 插件                           │         │
│ ├── node_modules/        ├──────┼►│ init                                   ├─┼──────┼────►│ ├── initialize        ← DSHRuntime.init            │         │
│ └── plugins/             │      │ │ 用户 Profile + 框架 patch              │ │      │     │ ├── session.assistant.delta                        │         │
│                          │      │ │ 构造 trpc-cordis.patch.yaml（覆盖）    │ │      │     │ │   ← agent/assistant-stream                       │         │
└──────────────────────────┘      │ └────────────────────────────────────────┘ │      │     │                                                    │         │
                                  │ run(run_input) ── session/trpc-prompt     ├──────┼────►│ ├── session/trpc-prompt ← DSHRuntime.run           │         │
                                  │ destroy()     ── shutdown                  ├──────┼────►│ └── shutdown          ← DSHRuntime.destroy         │         │
                                  │                                            │      │     └────────────────────────────────────────────────────┘         │
                                  │ 内部：                                     │      │                   ▲ 被使用                       ▲ 被使用          │
                                  │ ├── dsh 子进程         spawn / stop        │      │     ┌────────────────────────────┐ ┌────────────────────────────┐  │
                                  │ ├── DshClient request() / subscribe()     │      │     │ trpc-session-backend 插件  │ │ trpc-request-context 插件  │  │
                                  │ └── sessionId → Queue（client 内部）       │      │     │                            │ │                            │  │
                                  │                                            │      │     └────────────────────────────┘ └────────────────────────────┘  │
                                  └────────────────────────────────────────────┘      │                                                  ▼ meta            │
                                                                                      │                                    ┌────────────────────────────┐  │
                                                                                      │                                    │ 用户插件                   │  │
                                                                                      │                                    │ business tools             │  │
                                                                                      │                                    └────────────────────────────┘  │
                                                                                      │                                                                    │
                                                                                      │     ┌────────────────────────────────────────────────────┐         │
                                                                                      │     │ DSH AgentLoop / tools / skills                     │         │
                                                                                      │     └────────────────────────────────────────────────────┘         │
                                                                                      │                                                                    │
                                                                                      └────────────────────────────────────────────────────────────────────┘
```

Python 侧的 `DSHRuntime` 是 DSHAgent 内部的运行时层，只负责和 JS 侧的 `DSHProcess` 对接；tRPC Event 的转换和 `Session.state` 的读写留在 DSHAgent 层。图中的 `trpc-session-backend` 只在 `custom_persistent=False` 时安装；`True` 时没有这个插件，session 持久化由用户 profile 里的插件提供。两边的方法对应关系：

| Python `DSHRuntime` | JS handle | 语义 |
|---|---|---|
| `init()` | `initialize` | 拉起 runtime，握手 |
| `destroy()` | `shutdown` | 停止 runtime，回收进程 |
| `run(run_input)` | `session/trpc-prompt` | 提交一轮请求，逐帧 yield，读到 `status idle` 结束 |
| `get_jsonl(session_id)` | `session/trpc-jsonl` | 取本轮最终 JSONL，只在 `custom_persistent=False` 时调用 |

`session.assistant.delta` 是 server → client 的推送，不是 Python 方法；它是唯一新增的通知，`session.event` / `session.status` 复用官方。

**调用时序。**

正常一轮：

```text
DSHRuntime (Python)            DSHProcess                          DSH AgentLoop
   │                              │                                      │
   │ rpc.subscribe(sessionId)     │                                      │
   │ session/trpc-prompt          │                                      │
   │ { sessionId, contentBlocks,  │                                      │
   │   jsonl, cwd, meta, model? } │                                      │
   ├─────────────────────────────►│                                      │
   │                              │ startRun(req)                        │
   │                              │ jsonl 为空?                          │
   │                              │  ├─ 是 → agents.create(              │
   │                              │  │        { meta: { cwd } })         │
   │                              │  └─ 否 → backend.seed(jsonl)         │
   │                              │           + agents.resume(...)       │
   │                              │ (req.model ?? defaultModel)          │
   │                              │   不同才 agent.model.select(...)     │
   │                              │ subscribe assistant-stream           │
   │                              │ agent.followup(userMessage)          │
   │◄── receipt {messageId} ──────┤                                      │
   │                              │◄── assistant-stream chunk ───────────┤
   │◄── session.assistant.delta ──┤                                      │
   │                              │◄── session/event ────────────────────┤
   │◄── session.event(tool/call) ─┤                                      │
   │                              │◄── session/event ────────────────────┤
   │◄── session.event(tool/result)┤                                      │
   │                              │◄── turn/end ─────────────────────────┤
   │◄── session.event(turn/end) ──┤                                      │
   │◄── session.status(idle) ─────┤                                      │
   │                              │                                      │
   ├── session/trpc-jsonl ───────►│                                      │
   │◄── {jsonl} ──────────────────┤                                      │
```

`run()` 先 `rpc.subscribe(sessionId)` 再发 prompt，收到 `status idle` 后退出订阅；这样 receipt 之后紧接着到达的通知不会落在没有队列的 session 上。首轮 `jsonl` 为空，`agents.create()` 由 DSH 建 header；后续轮 `backend.seed()` + `agents.resume()` 恢复。`session.event` 的 `event` 直接 append 到内存 session，`turn/end` 之后用 `status idle` 收尾，Python 再调 `session/trpc-jsonl` 取回最终快照。上面的时序和结论是 `custom_persistent=False` 的；`True` 时 prompt 里没有 `jsonl`，`TrpcJsonRpcServer` 用 `ctx.sessionPersistence.stat(sessionId)` 判断 create/resume，不 append 内存 session，也不写 `Session.state`。

一个 session 同一时刻只允许一轮：`TrpcJsonRpcServer` 维护 `sessionId → RunSession`，重复的 `session/trpc-prompt` 直接回 `session busy`，一轮结束（`status idle`）后再从 map 里删掉。不同 session 各自有 `RunSession`，可以并发；`DshClient` 的 notification 分发线程按 `sessionId` 把通知投递到各自的 asyncio 队列。这样 `sessionId` 本身就是 run 的路由键，不需要额外的 `runId`。

**类与接口。**

`DSHAgent` 对外只有构造、`init`、`destroy`，以及继承自 `BaseAgent` 的 `run_async`；真正的 DSH 适配拆给 `DSHRuntime`。类关系：

```text
DSHAgent
├── DSHRuntime
│   └── DshClient
└── _EventConverter（每轮一个实例）
```

`DSHAgent` 的类定义见本节开头；下面是它依赖的类型和 runtime 接口。

```python
class DSHProviderAPI(str, Enum):
    OPENAI_COMPLETIONS = "openai-completions"
    OPENAI_RESPONSES = "openai-responses"
    ANTHROPIC_MESSAGES = "anthropic-messages"
    GOOGLE_GENERATIVE_AI = "google-generative-ai"

@dataclass(kw_only=True)
class DSHModel:
    id: str
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    default: bool = False

@dataclass
class DSHRunModel:
    provider: str
    model: str
    reasoning_effort: str | None = None
    api_key: str | None = field(default=None, repr=False)

@dataclass(kw_only=True)
class DSHModelProvider:
    provider: str
    api: DSHProviderAPI
    base_url: str
    models: list[DSHModel]
    api_key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

@dataclass
class DSHConfig:
    dsh_bin: str | None = None
    dsh_home: str | None = None
    profile: str | None = None
    patches: tuple[str, ...] = ()
    model: DSHModelProvider | list[DSHModelProvider] | None = None
    runtime_cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    initialize_timeout_seconds: float = 30.0
    request_timeout_seconds: float | None = None
    shutdown_timeout_seconds: float | None = 1.0

@dataclass
class DSHRunInput:
    session_id: str
    content_blocks: list[JsonObject]  # text / image / file blocks；默认转换后交给回调
    cwd: str | None = None
    jsonl: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    model: DSHRunModel | None = None

    def to_params(self) -> dict[str, object]:
        # model 为 None 时不输出，服务端使用 runtime 默认模型；jsonl 为 None 时不输出。
        ...

# Notification 直接用 deepseek_harness.Notification（method + payload）
Notification = HarnessNotification

@dataclass(frozen=True)
class DeltaFrame:
    kind: Literal['text', 'reasoning']
    text: str

    @classmethod
    def from_payload(cls, payload: JsonObject) -> DeltaFrame | None: ...

@dataclass(frozen=True)
class EventFrame:
    event_type: str
    data: JsonObject

    @classmethod
    def from_payload(cls, payload: JsonObject) -> EventFrame | None: ...

@dataclass(frozen=True)
class StatusFrame:
    status: Literal['idle', 'running']

    @classmethod
    def from_payload(cls, payload: JsonObject) -> StatusFrame | None: ...

Frame = DeltaFrame | EventFrame | StatusFrame

class DSHRuntime:
    def __init__(self, dsh_conf: DSHConfig, *, custom_persistent: bool = False) -> None: ...
    async def init(self) -> None: ...
    async def destroy(self) -> None: ...
    async def run(self, run_input: DSHRunInput) -> AsyncIterator[Frame]: ...
    async def get_jsonl(self, session_id: str) -> str: ...

class DshClient:
    def __init__(self, config: HarnessConfig) -> None: ...
    async def start(self) -> None: ...
    async def request(self, method: str, params: dict,
                      *, timeout_seconds: float | None = None) -> dict[str, Any]: ...
    async def initialize(self, *, cwd: str, model_spec: dict | None,
                         timeout_seconds: float) -> InitializeResponse: ...
    @asynccontextmanager
    async def subscribe(self, session_id: str) -> AsyncIterator[asyncio.Queue[Notification]]: ...
    async def stop(self) -> None: ...
```

`DSHAgent` 的构造参数：

| 参数 | 类型 | 说明 |
|---|---|---|
| `name` | `str` | Agent 名称，传给 `BaseAgent` |
| `dsh_conf` | `DSHConfig` | 启动、workspace 和模型配置；必填 |
| `description` | `str` | Agent 描述，可选 |
| `custom_persistent` | `bool` | 默认 `False`：框架托管 JSONL；`True`：用户插件负责存取 JSONL，框架不传 `jsonl`、不调 `session/trpc-jsonl`、不写 `Session.state` |
| `custom_dsh_input` | `Callable[[InvocationContext, DSHRunInput], Awaitable[None]] \| None` | 单轮回调；原地改 `run_input` 的 content_blocks / cwd / meta / model，不需要返回值；`custom_persistent=False` 时还可以改 jsonl。默认转换跳过的 `file_data` 可以在这里补 block |
| `before_model_callback` | `ModelCallback \| None` | 复用 `trpc_agent_sdk.agents` 的 callback 类型；本轮第一个转换出 Event 的 DSH frame 触发一次（不是模型请求发出前），传空 `LlmRequest()`；修改 `LlmRequest` 不影响 DSH，返回值忽略 |
| `after_model_callback` | `ModelCallback \| None` | 每个 `assistant/message` 转出的 Event 触发一次，直接传该 Event（`Event` 继承 `LlmResponse`）；回调用于观察 Python 侧 Event，建议只读；修改只影响 Python 侧事件内容，不影响 DSH 实际执行；不按 delta 触发 |
| `before_tool_callback` | `ToolCallback \| None` | assistant Event 里的 `function_call` part 触发，传 `BaseTool` 代理、`FunctionCall.args` 和 `None`；不是执行前钩子，DSH 不等回调结束才执行工具；回调建议只读，修改只影响 Python 侧事件，不影响 DSH；不解析 `tool/call` frame |
| `after_tool_callback` | `ToolCallback \| None` | `tool/result` Event 里的 `function_response` part 触发，传 `BaseTool` 代理、尽量从本轮 assistant Event 补齐的 `args` 和 `FunctionResponse.response`；回调建议只读；`args` 来自前面已经 trace/yield 的 assistant Event，修改不影响 DSH 也不保证进入后续 trace/session |

`DSHConfig` 的字段分三组：

| 字段 | 用途 |
|---|---|
| `dsh_bin` / `patches` / `env` / 三个 timeout | 原样映射到 `HarnessConfig` |
| `dsh_home` / `profile` | 必填；`dsh_home` 是 DSH home，`profile` 是用户提前创建好的 profile 名字 |
| `runtime_cwd` | dsh 子进程的工作目录，也是新会话的默认 cwd；不填时用 Python 进程 cwd |
| `model` | `DSHModelProvider \| list[DSHModelProvider] \| None`；provider route 和模型目录。`None` 表示由 DSH profile 决定 route 和默认模型（读取 `agentDefaultModel`），不生成 route，也不校验 `DSHRunInput.model`；多个模型时必须且只能有一个 `DSHModel(default=True)` |

`DSHConfig` 和 `DSHRunInput` 都是普通 dataclass，不是 frozen；`DSHConfig` 允许构造后调整，`DSHRunInput` 允许 callback 原地改。`DSHConfig` 的调整要在构造 `DSHAgent` 之前完成；运行中改字段不会重启子进程。`DSHModelProvider.api_key` 不出现在 `repr` 里，`DSHAgent.dsh_conf` 也设为 `exclude=True`。

`dsh_home` 是 DSH 的 home 根目录，`profile` 只是 profile 的名字，两者按 DSH 的目录约定拼出真正的 profile 目录：

```text
profile_dir = <dsh_home>/profiles/<profile>
```

例如：

```python
DSHConfig(
    dsh_home="/workspace/work/trpc-agent-python/examples/dsh_agent/dsh-home",
    profile="custom",
)
```

对应的目录结构：

```text
examples/dsh_agent/
└── dsh-home/                         ← dsh_home
    ├── profiles/
    │   └── custom/                   ← profile_dir
    │       ├── package.json
    │       ├── cordis.yml
    │       └── cordis.patch.yml
    ├── attachments/
    └── storages/
```

`profile` 不要写成路径；写成 `profile="dsh-home/profiles/custom"` 会拼成 `dsh-home/profiles/dsh-home/profiles/custom`。`profile_dir` 必须提前存在，否则 `DSHRuntime.init()` 会抛 `FileNotFoundError`。

`dsh_home` 和 `profile` 都是必填，`DSHConfig.__post_init__` 会校验它们非空；`dsh_home` 的相对路径按 **Python 进程的 cwd** 解析。`runtime_cwd` 会 `expanduser/resolve`；`DSHRunInput.cwd` 可能是远端 sandbox 路径，原样交给 DSH 的 `meta.cwd`，由 DSH 写进 header，不做本地 `Path.resolve()`。

`DSHAgent` 的方法职责：

| 方法 | 职责 |
|---|---|
| `__init__` | 保存 `dsh_conf` / `custom_dsh_input`；不创建 `DSHRuntime` |
| `init()` | 首次调用时创建 `DSHRuntime`，再转调 `DSHRuntime.init()`，拉起 dsh、完成握手；`DSHConfig.model` 有配置时模型来自该配置，为 `None` 时从 DSH profile 的 `agent-default-model` 读取默认模型；顺序重复调用 no-op |
| `destroy()` | 转调 `DSHRuntime.destroy()`，shutdown、回收子进程，并把 `_runtime` 置空；顺序重复调用 no-op |
| `_prepare_run(ctx)` | 构造本轮 `DSHRunInput`：转换 text / inline_data / base64 data URI，跳过不支持的 `file_data` 并打 warning；托管模式从 `Session.state` 读 JSONL，用户自管模式用 `None`；跑 `custom_dsh_input`，校验 jsonl 和整体字段，再按最终选中的模型解析默认 `reasoning_effort` |
| `_run_async_impl(ctx)` | 创建 `_EventConverter`、消费 `Frame` 并 yield tRPC Event；按事件触发 model/tool callbacks；托管模式在正常完成或 `runtime.run()` 抛错后通过 `session/trpc-jsonl` 取回最终 JSONL，放进不可见 Event 的 `state_delta` |

`DSHConfig.__post_init__` 会调用 `default_model()` 校验并提取默认模型：只有一个 `DSHModel` 时直接把它作为默认模型返回，不修改它的 `default` 字段；有多个 `DSHModel` 时必须且只能有一个 `default=True`，否则抛 `ValueError`。`default_model()` 每次调用都会从 `DSHConfig.model` 的当前配置重新计算，返回对应的 `DSHRunModel`；`DSHConfig.model` 为 `None` 时返回 `None`。

`DSHRuntime.init()` 负责发 `initialize`。模型来自 `DSHConfig.model` 解析出的默认 provider/model：

- `DSHModelProvider` 或列表中的每一项生成一条 `llm-pi-ai` route：`provider` 是 route key，`api` 是协议，`base_url` 写 `baseURL`，`models` 写模型目录（`max_tokens` 写该模型的 `maxTokens`）。
- 每条生成的 route 都注入独立的 `TRPC_DSH_<PROVIDER>_API_KEY` 环境变量，并在 route 里用 `apiKeyEnv` 引用。provider 设置了 `api_key` 时导出真实值；没有设置时导出非空占位值 `unused`（不读取 `DSHConfig.env` 里的同名变量）。占位值用于通过 DSH 的凭据解析和协议预检查（例如 pi-ai 的 `google-generative-ai` 要求 `options.apiKey` 非空）；每轮 `DSHRunModel.api_key` 会通过协议对应的 auth header 覆盖它，未提供每轮 key 时请求会带着占位值在网关侧认证失败。
- 框架把 `{provider route key: api}` 通过插件配置 `providerApis` 传给 `trpc-jsonrpc-server`，供每轮 `api_key` 选择认证 header；`DSHConfig.model=None` 时映射为空，profile-managed 模式不支持每轮 `api_key`。
- `DSHConfig.model=None` 时不生成 patch，由 DSH profile 决定 route 和默认模型。此时 `initialize` 不带 provider/model，`trpc-jsonrpc-server` 会从 `ctx.get('agentDefaultModel')?.currentSelection()` 读取 profile 的默认选择并校验后使用；如果 profile 没有 `agentDefaultModel` 或 selection 为空，`initialize` 抛明确错误。用户自己配 profile 时，`llm-pi-ai` provider 和 `agent-default-model` 都需要配好，否则模型调用失败由用户配置负责。
- `DSHConfig.model` 有配置时，`initialize` 由 Python 序列化 `default_model()` 得到 `provider` / `model` / `reasoningEffort` 传给 server，`DSHRunInput.model` 按配置的 provider/model 目录校验；`DSHConfig.model=None` 时框架不校验 `DSHRunInput.model`，由 DSH 侧处理。

`DSHRunModel.to_spec()` 生成 `initialize` 和每轮 `session/trpc-prompt` 使用的 `provider` / `model` / `reasoningEffort`；每轮 `api_key` 非空时额外生成 `apiKey`，`base_url` / provider `api_key` / `apiKeyEnv` 不通过 JSON-RPC 传。`_prepare_run` 初始化 `DSHRunInput.model` 时只填默认模型的 `provider` / `model`，不预填默认模型的 `reasoning_effort`（`DSHConfig.model=None` 时为 `None`）；每轮 `custom_dsh_input` 可以直接改它的 `provider` / `model` / `reasoning_effort` / `api_key` 字段或整体替换成新的 `DSHRunModel`。回调结束后、校验通过后，如果 `reasoning_effort` 仍为 `None`，框架按最终选中的 `provider/model` 从模型目录解析对应 `DSHModel.reasoning_effort`；回调显式设置的非空值优先，目标模型没有配置时省略 `reasoningEffort`。这样只修改 `provider` / `model` 不会错误继承默认模型的 effort。`run_input.model=None` 时 `to_params()` 省略 `model` 字段，`trpc-jsonrpc-server` 会按 runtime 默认模型执行本轮选择；要沿用上一轮模型需要显式传入同一个 `DSHRunModel`。

**每轮 API key（per-turn `api_key`）。**

`DSHRunModel.api_key` 用于每个用户或每次 invocation 使用不同凭据的场景，覆盖 provider route 的静态 `api_key` 或 `headers` 里的认证头。Python 侧只负责把 key 放进本轮 `session/trpc-prompt` 的 `model.apiKey`；auth header 由 `trpc-jsonrpc-server` 在 DSH 发起 pi-ai 请求时构造，路由和协议来自 `providerApis` 插件配置。

```text
custom_dsh_input
  run_input.model.api_key = user_api_key
        │
        ▼
DSHRunModel.to_spec() → { provider, model, reasoningEffort?, apiKey }
        │  JSON-RPC session/trpc-prompt
        ▼
trpc-jsonrpc-server.prompt()
  _prepareModel()
    ├─ 取出 apiKey → perTurnApiKeys[sessionId]
    └─ 从 model 里去掉 apiKey → req.model
        │
        ├─ agent.model.select(req.model)     # 不带 apiKey
        ├─ agent.followup(message)
        │
        ▼
llm-pi-ai 发起推理请求
  llm-pi-ai/request-headers(request, headers, next)
    ├─ 按 request.sessionId 查 perTurnApiKeys
    ├─ provider 匹配才注入，不匹配不覆盖
    ├─ openai-completions / openai-responses → Authorization: Bearer <key>
    ├─ anthropic-messages                     → x-api-key: <key>
    └─ google-generative-ai                   → x-goog-api-key: <key>
        │
        ▼
provider 网关
        │
  turn 结束 / dispose() → 删除 perTurnApiKeys[sessionId]
```

- `apiKey` 只在 `session/trpc-prompt` 请求里传输，进入 server 后保存在内存的 `sessionId -> {provider, api, apiKey}` map 中；调用 `agent.model.select()` 前会从 selection 里移除，因此不会进入 DSH session JSONL、`meta`、`trpcRequestContext` 或日志。
- 每轮 key 只注入 provider 匹配的推理请求；同 session 的辅助调用只要 `request.sessionId` 和 provider 匹配也会使用这个 key。`RunSession.dispose()` 删除对应 map 项，错误路径同样清理。
- `DSHConfig.model=None` 时 Python 不知道 profile 里 route 的协议，`providerApis` 为空；带 `apiKey` 的 prompt 会被 server 以明确错误拒绝，profile-managed 模式仍可使用不带 `apiKey` 的请求。
- 所有协议在 provider 没有静态 `api_key` 时都使用 route 的 `apiKeyEnv` 占位值 `unused`，`llm-pi-ai/request-headers` 写入的 auth header 会覆盖它；`google-generative-ai` 的 `options.apiKey` 预检查也由一个非空值通过。`@google/genai` 的 `addKeyHeader()` 发现已有 `x-goog-api-key` 后不会再追加占位值。

模型切换时的上下文窗口检查、历史压缩和溢出恢复由 DSH 负责：DSH base profile 默认启用 `compaction-basic`（`auto=true`），在 `agent/request` 上发现请求模型变化时，会在提交新请求 header 前按目标模型的 `contextWindow` / `maxTokens` 和 compaction 策略检查上下文压力；超过阈值会先对历史做 prune / summarize，降到阈值以下才继续，压缩失败会抛 `MODEL_SWITCH_COMPACTION_FAILED` 并保留旧请求模型。请求如果仍触发上下文溢出，`agent/request-error` 会对 `CONTEXT_WINDOW_EXCEEDED` 执行 overflow recovery 并重试。容量来自 `llm-pi-ai` 模型目录（自定义 route 未显式声明时使用 pi-ai 默认容量）；Python 侧只透传本轮模型选择，不做 token 预估、历史截断或压缩，也不单独提供 `context_window` 字段。

`Notification` 是 `{ method, payload }`；`DshClient` 从 `payload["sessionId"]` 取路由键。`Frame` 是三种通知的 union：`DeltaFrame`（助手流）、`EventFrame`（`session.event` 信封：`event_type` / `data`）、`StatusFrame`（`session.status`）。各个 `from_payload()` 只做字段提取和校验，`EventFrame.data` 直接引用 payload 里的 dict，不做 JSON 二次解析或深拷贝。`_EventConverter.convert()` 用 `isinstance()` 分派；`StatusFrame` 只用于 runtime 判断 `idle`，不转成 tRPC Event。

关系：`DSHAgent` 持有 `DSHRuntime`；每轮 `_run_async_impl` 创建一个 `_EventConverter`，把 `DeltaFrame` / `EventFrame` 转成 tRPC Event。`DSHRuntime` 自己负责 spawn/stop dsh 子进程，并持有 `DshClient`。`DshClient` 用官方 `HarnessClient` 启动进程、走 `session/trpc-prompt`；它额外起一个 notification 分发线程，从 `HarnessClient.next_notification()` 读取通知，按 `sessionId` 投递到 asyncio 队列。`DSHRuntime.run(run_input)` 用 `async with client.subscribe(run_input.session_id) as queue` 订阅本 session，再通过 `asyncio.to_thread` 发 `session/trpc-prompt`（参数由 `run_input.to_params()` 生成），之后从 `queue` 持续取通知并 yield `Frame`，直到 `session.status idle`。`custom_persistent=True` 时 prompt 不带 `jsonl`，runtime 也不调 `get_jsonl()`。事件转换放在 `_agent.py` 的 `_EventConverter` 里，会话快照的读写留在 `DSHAgent` 层，都不单独建模块，也不塞进 `DSHRuntime`。

**model/tool 回调（callbacks）。**

`DSHAgent` 的 model/tool 回调直接复用 `trpc_agent_sdk/agents/_callback.py` 里已有的 `ModelCallback` / `ToolCallback` 定义，和 `LlmAgent` 使用同一套字段类型和调用签名；`before_agent_callback` / `after_agent_callback` 继续由 `BaseAgent` 的 `AgentCallbackFilter` 提供。不新增 callback 类型，也不扩展 JSON-RPC 协议：DSH 已经把全部 `session.event` 推给 Python，回调只消费 `event = converter.convert(frame)` 转出的结果。每轮 `_run_async_impl` 创建一个 `_CallbackInvoker`，本轮的 `before_model_called` 标记和 `pending_tool_args` 都收在它内部，run 结束随实例丢弃。

```text
DSHAgent._run_async_impl(ctx)
        │
        │ 每轮创建
        ▼
 _CallbackInvoker(ctx, 四个 callback)
   _before_model_called / _pending_tool_args
        │
        │ async for frame in runtime.run(run_input):
        ▼
 event = converter.convert(frame)
        │
        ├── event is None ──────────────► skip
        │
        └── await callback_invoker.on_event(event)
               │
               ├── 首个 event ─────────► before_model_callback(ctx, LlmRequest())  ← 每轮只触发一次
               │
               ├── event.partial is True ─► return（流式 delta 不触发其他回调）
               │
               ├── FunctionResponse parts ─► after_tool_callback(
               │                                  ctx,
               │                                  _DSHTool(name, call_id),
               │                                  args,
               │                                  response,
               │                              )
               │
               └── assistant Event
                      ├─► after_model_callback(ctx, event)
                      └─► for each FunctionCall part:
                            ├─► _pending_tool_args[call_id] = args
                            └─► before_tool_callback(
                                    ctx,
                                    _DSHTool(name, call_id),
                                    args,
                                    None,
                                )
```

| 回调 | 触发来源 | 回调参数 | 能读取的内容 | 限制 |
|---|---|---|---|---|
| `before_model_callback` | 本轮第一个转换出 Event 的 DSH frame 触发一次（不是模型请求发出前） | `(ctx, LlmRequest())` | 无 | 每轮 run 只触发一次；`LlmRequest` 是空的，`contents` / `config` / `tools_dict` / `model` 不做映射，改了也不影响 DSH；DSH 不会在 `step/start` 把完整请求发给 Python |
| `after_model_callback` | `assistant/message` 转出的 Event | `(ctx, llm_response)` | Event 对象，`Event` 继承 `LlmResponse`，可读 `content`（text、reasoning、tool calls）、`usage_metadata`、`interrupted` | 每个完整 `assistant/message` 触发一次，不按 delta 触发；没有 `assistant/message` 的失败/中止 attempt 不触发；回调建议只读，修改只影响 Python 侧事件内容，不影响 DSH 实际执行 |
| `before_tool_callback` | assistant Event 里的 `function_call` part | `(ctx, tool, args, None)` | `tool.name`、`tool.call_id`、`FunctionCall.args` | 不解析 `tool/call` frame；没有 `function_call` 就不触发；`tool` 只是 `BaseTool` 代理，没有真实 description 或 schema；不是执行前钩子，DSH 不等待回调结束才执行工具；回调建议只读，修改不影响 DSH 工具执行 |
| `after_tool_callback` | `tool/result` Event 里的 `function_response` part | `(ctx, tool, args, response)` | `tool.name`、`tool.call_id`、`args`、`response`（即 `FunctionResponse.response`，通常为 `{"result": ...}`，出错时带 `is_error=True`） | `args` 按 `call_id` 从同一轮前面 assistant Event 的 function call 取，找不到就给 `{}`；回调建议只读；`args` 来自前面已经 trace/yield 的 assistant Event，修改不影响 DSH 也不保证进入后续 trace/session；DSH 的 `meta` 不在 Event 里，不额外映射 |

调用规则和只读约定：

- 不再有独立的 `_EventCallbackDispatcher` 或 `callbacks.dispatch(frame)`；`_run_async_impl` 每轮创建一个 `_CallbackInvoker`，收到 `converter.convert(frame)` 的非空 Event 后调用 `callback_invoker.on_event(event)`。`tool/call` frame 本身不产 Event，所以 `before_tool_callback` 在 assistant Event 转出时按其中的 `function_call` 触发，`after_tool_callback` 在 `tool/result` Event 转出时按 `function_response` 触发。
- `_CallbackInvoker` 放在 `_agent.py` 里、`DSHAgent` 后面，不导出到 `plugins/dsh/__init__.py`；本轮状态 `_before_model_called`、`_pending_tool_args` 都在实例内部。`_pending_tool_args` 按本轮 assistant Event 填充，run 结束、异常或 cancel 时随 `_CallbackInvoker` 一起丢弃，不跨 run 共享，不需要单独的清理代码。其他 DSH session（例如 subagent）的通知在 `DshClient` 按 `sessionId` 订阅时已经被过滤，不会进入当前 invocation。
- `_DSHTool` 是内部的 `BaseTool` 子类，只暴露 `name` 和本次 `call_id`，`description` 为空，`_run_async_impl` 抛错表示工具只在 DSH runtime 里执行。
- `_EventConverter` 保持原有的 `frame -> Event` 解析，不依赖 `DSHAgent`；回调侧只消费转换后的 Event 结构。`_CallbackInvoker._invoke` 复用 `CallbackFilter.canonical_callbacks`，支持单个回调或列表、同步或 async 函数，按回调列表顺序逐个 `await`，不并发建 task。回调返回值全部忽略；回调抛出的普通 `Exception` 记 warning 后继续（fail-open），不影响 DSH 流程；`asyncio.CancelledError` 和 `KeyboardInterrupt` 优先传播，不属于 fail-open 捕获范围。
- 回调拿到的是转换后的 Python 侧对象：`after_model` 直接收到 Event，`before_tool` 的 `args` 和 `after_tool` 的 `args` / `response` 是 Event 里解析出的 dict。回调修改这些对象不会影响 DSH 的实际行为（模型请求和工具执行都不变），只会影响用户看到的 Python 侧事件内容（随后 trace、yield 和写入 Session 的 Event）；回调建议只读，开发者自行权衡使用 callbacks 的收益。`LlmRequest()` 和 `_DSHTool` 每次调用新建；`before_model` 的 `LlmRequest` 改了不影响 DSH 流程。返回值始终被忽略，不会影响 DSH、事件流或其他回调。
- `after_tool_callback` 的 `args` 来自前面已经 trace / yield 的 assistant Event，当前 tool-result Event 只有 `FunctionResponse.response`；修改 `args` 不保证出现在后续 trace / Session，不建议依赖这个行为。
- `ModelCallback` / `ToolCallback` 在 `LlmAgent` 下通过返回值短路或替换请求、响应、工具结果的能力在 `DSHAgent` 下不生效；需要修改 DSH 行为时应使用 DSH 插件或自定义 runtime。
- 测试覆盖事件顺序、空 `LlmRequest`、首个转换 Event 才触发 `before_model`、回调直接拿到转换后的 Event/args/response、fail-open、没有 `assistant/message` 不触发 `after_model`、`before_tool` 无回调时 `after_tool` 仍能拿到 args、同轮多个 tool-call / tool/result 按 `call_id` 匹配以及畸形 tool 事件跳过。

### trpc-jsonrpc-server

**为什么要新增 trpc-prompt / trpc-jsonl。**

官方 server 的接口不够用，主要有两个缺口：

| 缺口 | 官方接口 | 问题 |
|---|---|---|
| 流式返回 | `session/prompt` 只回 receipt；官方 Python SDK 的 `Session.run()` 同步阻塞，只返回 `RunResult`；`on_notification` 是等待 response 期间的回调，不是长驻订阅；server 也没有转发 `agent/assistant-stream` | 拿不到逐 token 的 delta |
| 请求定制 | `session/prompt` / `session/query` 只接收 `contentBlocks`；也没有入参/出参承载 JSONL 快照 | 每轮的 metadata、cwd、session 快照都没地方传 |

另外，官方接口 `session/query` 只返回 receipt，结束要再调 `session/wait`，JSONL 还得从本地文件读，所以也拿不到快照。举个例子：用户问“读一下 README 并总结”。

1. 客户端调 `session/query`，server 立刻回 `{kind: "prompt", messageId}`。这只是“消息收下了”，turn 才刚开始跑。
2. 真正的输出走 `session.event` notification（tool/call、assistant/message）；客户端不订阅就看不到。`assistant/message` 是每个 LLM step 结束后的完整消息，不是 token 级 delta。
3. 客户端想知道跑完没有，再调 `session/wait`；它等到 agent idle 后只回 `{}`，没有回答文本，也没有 JSONL。
4. 客户端可以一直订阅 `session.event`，按 `seq` 把事件 append 到本地 JSONL，自己维护快照；但官方 server 没有转发 `agent/assistant-stream`，token 级输出仍然拿不到。

所以需要我们自己扩展接口：

```text
session/trpc-prompt    带 meta + contentBlocks + cwd + model? 进来，同步返回 receipt；
                       custom_persistent=False 时还带 jsonl
                       输出走通知：session.assistant.delta / session.event / session.status
session/trpc-cancel    中断当前 session 在跑的 turn，只发信号；
                       结算仍然走 session.status idle
session/trpc-steer     往当前 session 在跑的 turn 里追加一条用户消息，
                       DSH 在下一个 step claim；同步返回 { accepted }
session/trpc-jsonl     返回当前 session 的权威 JSONL 快照；
                       只在 custom_persistent=False 时使用
```

**扩展官方实现。**

`trpc-jsonrpc-server` 在官方 `@deepseek-ai/dsh-sdk-jsonrpc-server` 的实现上扩展，但不继承它的 server 类：

- transport 复用 `JsonRpcLineTransport` 的 stdio 按行分帧
- 不复用 `HarnessSdkJsonRpcServer`。它的构造函数绑定 notification 语义和一次性 `initialize` 的 session 管理；我们需要每轮指定模型参数、由请求携带 JSONL 快照，继承会把这些不需要的行为一起带进来，还会让同一个 session 同时挂在官方的 `sessions` map 和我们的 `runs` map 上
- 按官方 server 的 handle 分发方式写出 `TrpcJsonRpcServer`，只保留自己的 `initialize` / `shutdown`，新增 `session/trpc-prompt` / `session/trpc-cancel` / `session/trpc-steer` / `session/trpc-jsonl`
- 复用官方 `session.event` / `session.status` 通知；额外订阅 `agent/assistant-stream`，转成 `session.assistant.delta`
- response 保持“一个 id 一个 response”：`session/trpc-prompt` 只回 receipt，一轮的输出和结束都走通知，不再扩展出多帧 response

DSHAgent 走 `session/trpc-prompt` / `session/trpc-cancel` / `session/trpc-steer` / `session/trpc-jsonl`；`session.event` / `session.status` 继续使用。官方其余方法不暴露。

整体架构、调用时序和 Python 侧设计见上一节 `### DSHAgent`；这一节只讲 JS 侧的插件实现和协议。

**JS 侧类与接口。**

`trpc-jsonrpc-server` 插件入口只暴露 `apply(ctx)`，内部类负责分发、run 生命周期和 delta 写出：

```ts
export function apply(ctx: Context, config?: { providerApis?: Record<string, string> }): void

class TrpcJsonRpcServer {
  handleRequest('session/trpc-prompt', params): Promise<{ messageId: string }>
  handleRequest('session/trpc-cancel', params): Promise<{ accepted: boolean }>
  handleRequest('session/trpc-steer', params): Promise<{ accepted: boolean }>
  handleRequest('session/trpc-jsonl', params): Promise<{ jsonl: string }>
  startRun(params: TrpcPromptParams): Promise<{ messageId: string }>
}

class RunSession {
  start(): Promise<{ messageId: string }>
  onAssistantFrame(frame): void
  dispose(): Promise<void>
}

interface TrpcSessionBackend {
  seed(sessionId: string, jsonl: string): void
  has(sessionId: string): boolean
  snapshot(sessionId: string): { jsonl: string } | undefined
  closeSession(sessionId: string): Promise<void>
  drop(sessionId: string): void
}

interface RunContext {
  sessionId: string
  meta: Record<string, unknown>
}

class TrpcRequestContext {
  set(context: RunContext): void
  get(sessionId: string): RunContext | undefined
  clear(sessionId: string): void
}
```

关系：`TrpcJsonRpcServer` 自己维护 `sessionId → RunSession` 的 map，重复 prompt 直接抛 `session busy`。`RunSession.start()` 分两条路径：

- `custom_persistent=False`：请求里带 `jsonl`。`jsonl` 为空时走 `ctx.agents.create({ sessionId, meta: { cwd }, agentOptions })`，由 DSH 建 header；非空时先 `backend.seed(sessionId, jsonl)`，再 `ctx.agents.resume({ resumeSessionId: sessionId, agentOptions })`。这里的 `backend` 是框架的 `trpcSessionBackend`，只在框架托管模式安装。快照 header 里的 format version 由 `trpc-session-backend` 和 `SESSION_FORMAT_VERSION` 校验。
- `custom_persistent=True`：请求里没有 `jsonl`。用 `ctx.sessionPersistence.stat(sessionId)` 判断 session 是否存在：存在就 `ctx.agents.resume({ resumeSessionId: sessionId, agentOptions })`，不存在就 `ctx.agents.create({ sessionId, meta: { cwd }, agentOptions })`；不 seed、不 drop，receipt 只有 `messageId`。

`initialize` 的模型来源分两种：`params` 带了 `provider` / `model` 时直接使用 Python 传入的选择；没带时读取 `ctx.get('agentDefaultModel')?.currentSelection()`，使用 DSH profile 配置的默认模型。两种来源都会经过 `ctx.llm.resolveCallConfig(model)` 校验，校验通过后写入 `defaultModel`；两种来源都拿不到 `provider` / `model` 时，`initialize` 抛明确错误。

`RunSession.start()` 根据 `shouldCreate` 决定 create 还是 resume；`agentOptions` 来自 `initialize` 校验后的 `defaultModel`。在 `agent.followup()` 前按 `req.model ?? defaultModel` 取本轮目标模型，和 `agent.model.current()` 比较 `provider` / `model` / `reasoningEffort`，不同时调用 `agent.model.select()`；请求省略 `model` 时也会显式切回 runtime 默认模型，不会沿用 session 里上一轮的选择。AgentLoop 通过 `sessionPersistence.create()` / `open()` 拿到 handle：框架托管模式是内存 handle，用户自管模式由用户插件决定。拿到 agent 后订阅 `agent/assistant-stream`、调用 `agent.followup()`，然后返回 `{ messageId }`。assistant-stream 的 chunk 由 `RunSession` 过滤到当前 agent，直接写 `transport.notify('session.assistant.delta', ...)`；`session.event` / `session.status` 仍由 `TrpcJsonRpcServer` 的全局监听转发。`TrpcJsonRpcServer` 收到 `status idle` 后调 `RunSession.dispose()`，再把它从 map 里移除。

`trpc-jsonrpc-server` 不再硬依赖 `trpcSessionBackend`：`inject` 里去掉它，构造时用 `ctx.get('trpcSessionBackend')` 读取，没有就按用户自管路径处理；`trpcRequestContext` 仍然必需。`session/trpc-jsonl` 只在 `trpcSessionBackend` 存在时可用，用户自管模式调用会返回明确错误。

`trpc-jsonrpc-server` 还监听 `llm-pi-ai/request-headers`：prompt 的 `model.apiKey` 由 `_prepareModel()` 校验后存入 `perTurnApiKeys`，并从传给 `agent.model.select()` 的 selection 里剥离；hook 按 `request.sessionId` 和 `request.provider` 找到对应记录，用插件配置 `providerApis` 选协议并设置 auth header。`RunSession.dispose()` 清理记录，`shutdown()` 最后再清空 map。

`RunSession` 开始时把 `{ sessionId, meta }` 写进 `TrpcRequestContext`，结束时清掉；业务工具和 policy 插件通过 `ctx.get('trpcRequestContext')` 按 `sessionId` 读取。`TrpcRequestContext` 单独做成插件，工具只依赖这个 service，不依赖 `trpc-jsonrpc-server`。

`session/trpc-cancel` 只做一件事：从 `runs` 里取出这一轮的 `RunSession`，调 `agent.cancel({ kind: 'user' })`，同步回 `{ accepted: true }`。`runs` 里没有这个 session，或者 `start()` 还没跑完（`run.started` 为 false），就回 `{ accepted: false }`，不抛错，调用方按幂等处理。Python 侧只在收到第一个 frame 之后才发 cancel，那时 `run.started` 必然已经是 true。取消后的 settle、`turn/end aborted` 和快照语义见上一节的「取消」。

`session/trpc-steer` 走同一套 `runs` 查找：拿到 `RunSession` 后把 `contentBlocks` 交给同一个 `RunSession._durablePromptContent()`（带 base64 的 image/file block 先换成 attachment 引用），再确认 `runs` 里还是同一个未 disposed 的 run，用 `createUserMessage({ content, source: { kind: 'user' } })` 包成用户消息，调 `run.agent.steer(message)`，回 `{ accepted: true }`。`contentBlocks` 预处理是异步的，期间 turn 可能已经结算，所以 `agent.steer()` 前会重新确认 run 还在，已结算就回 `{ accepted: false }`，不向已结束的 run 追加消息。`runs` 里没有这个 session 或 `run.started` 为 false 时同样回 `{ accepted: false }`。`steer()` 只把消息放进 next-step inbox，不打断正在跑的 step；claim 的时机、`user/message` 追加和本轮多一条 assistant message 的语义见上一节的「Steering」。

协议侧的类型：

```ts
interface TrpcPromptParams {
  sessionId: string
  contentBlocks: ContentBlock[]
  /** custom_persistent=False 时出现（首轮为空串）；True 时不出现 */
  jsonl?: string
  cwd?: string
  meta: Record<string, unknown>
  /** 可选的每轮 provider/model 选择；省略时使用 initialize 选择的默认模型 */
  model?: { provider: string; model: string; reasoningEffort?: string; apiKey?: string }
}

interface TrpcPromptResult {
  messageId: string
}

interface TrpcCancelResult {
  /** false 表示 server 上已经没有这一轮的 run（已结算或还没开始），调用方按幂等处理 */
  accepted: boolean
}

interface TrpcSteerParams {
  sessionId: string
  /** 与 session/trpc-prompt 同一套 content blocks */
  contentBlocks: ContentBlock[]
}

interface TrpcSteerResult {
  /** false 表示 server 上已经没有这一轮的 run（已结算或还没开始），调用方不落 steering event */
  accepted: boolean
}

interface TrpcJsonlResult {
  jsonl: string
}

interface AssistantDelta {
  sessionId: string
  kind: 'text' | 'reasoning'
  text: string
}
```

delta 只带 `kind` 和 `text`；tool call 走 `session.event`，不混在 delta 里。`session.event` / `session.status` 直接复用官方通知，没有新增字段。

### trpc-session-backend

> 这个插件只在 `custom_persistent=False`（框架托管）时安装。`custom_persistent=True` 时不插入它，也不 disable 用户 profile 里的 persistence 插件，改由用户自己提供 `SessionPersistence`，见本节末尾的「用户自管模式」。

**为什么不用官方 JSONL backend。**

dsh 的 AgentLoop 在 resume 时走 `ctx.sessionPersistence`：

```text
agents.resume({ resumeSessionId })
        │
        ▼
agent-loop.resume()
        │
        ├── sessionPersistence.open(id, 'write')   ← 拿 SessionHandle
        ├── handle.read(0)                         ← 读已有事件
        ├── session.append(...)                    ← 运行期写
        └── handle.flush()                         ← 持久化
```

官方 `session-persistence-jsonl` 把 handle 落到 `$DSH_HOME` 的 `.jsonl.zstd` 文件。`custom_persistent=False` 时，我们的会话状态在 tRPC `Session.state["_trpc_dsh_session"]`，每轮 `session/trpc-prompt` 都会带完整 JSONL 进来；如果继续用官方 backend，就会多一份本地文件作为第二 source of truth，还会引入 lease、清理、跨副本一致性问题。`custom_persistent=True` 时不走这个 backend，由用户的 `SessionPersistence` 插件决定存储。

`trpc-session-backend` 实现同一个 `SessionPersistence` seam（继承 `@deepseek-ai/dsh-session-persistence` 的 `SessionPersistence`），存储换成请求级内存：

- 不写磁盘，不依赖 `$DSH_HOME`
- 首轮 `create()` 接收 DSH 构造的 header，AgentLoop 照常 `ctx.agents.create()`
- 后续轮 `seed()` 从请求 JSONL 重建内存 session，AgentLoop 照常 `ctx.agents.resume()`
- 一轮结束由 `session/trpc-jsonl` 取回快照后 `drop()`，下一轮再从客户端快照重建

```text
┌──────────────────────────────────────────────────────────────┐
│ trpc-session-backend 插件                                    │
│                                                              │
│  ctx.sessionPersistence   ← AgentLoop 的 resume/open         │
│  ctx.trpcSessionBackend   ← trpc-jsonrpc-server 的 seed/drop │
│                                                              │
│  Map<SessionId, MemorySession>                               │
│  ├── header: SessionHeader                                   │
│  ├── events: SessionEvent[]                                  │
│  └── inheritedEventCount                                     │
└──────────────────────────────────────────────────────────────┘
```

`trpc-jsonrpc-server` 只依赖 `seed/has/snapshot/closeSession/drop` 这几个方法；`open/create/read/append/flush/stat/list` 是 `SessionPersistence` 的接口，由 AgentLoop 和 dsh 内部使用。插件加载时 `new TrpcSessionBackend(ctx)`，构造器里的 `super(ctx)` 把它注册成 `ctx.sessionPersistence`；插件再把同一实例挂成 `ctx.trpcSessionBackend`。

**profile patch。** 官方 profile 默认挂 `session-persistence-jsonl`；`custom_persistent=False` 时框架 patch 里要先把它 disable，再插入 `trpc-session-backend`：

```yaml
- id: session-persistence-jsonl
  disabled: true

- insert:
    - id: trpc-session-backend
      name: 'file:///.../trpc-session-backend.mjs'
```

否则两个 `SessionPersistence` provider 会冲突。`custom_persistent=True` 时不生成这段 patch，`session-persistence-jsonl`（或用户自己的 persistence 插件）保持 profile 里的原样。

> 0.2.1 的 runtime 只对 **profile 目录下** 的插件文件解析 `@deepseek-ai/*` 内置包；放在仓库目录里的 `file://` 插件会报 `ERR_MODULE_NOT_FOUND`。所以 `DSHRuntime.init()` 会把框架插件复制到 `<profile_dir>/.trpc-agent-XXXX/plugins/`，patch 也写在这个临时目录，`destroy()` 时删掉。用户 profile 不改。`custom_persistent=False` 复制 `trpc-session-backend.mjs` 和公共插件；`True` 只复制公共插件（`trpc-request-context.mjs`、`trpc-jsonrpc-server.mjs`）。

**一轮的生命周期。**

```text
RunSession.start()
   │
   ├── jsonl 为空?
   │    ├── 是 → ctx.agents.create({ sessionId, meta: { cwd } })
   │    │         └── AgentLoop → sessionPersistence.create(header)
   │    │                └── DSH 构造 header + 初始事件
   │    └── 否 → backend.seed(sessionId, jsonl)
   │              └── ctx.agents.resume({ resumeSessionId: sessionId })
   │                     └── AgentLoop → sessionPersistence.open(id, 'write')
   │
   ├── receipt { messageId }          （只是消息入队 receipt）
   ├── agent.followup(...)
   └── status idle
          └── RunSession.dispose()     （退订 + 关 agent handle）

turn 结束后，Python 侧再调 session/trpc-jsonl：
   ├── 等待 finish() 的 cleanup
   ├── backend.closeSession(sessionId)
   ├── backend.snapshot(sessionId)
   └── backend.drop(sessionId)
```

`custom_persistent=True` 时 `session/trpc-prompt` 不带 `jsonl`，`RunSession.start()` 用用户 profile 的 `SessionPersistence.stat(sessionId)` 判断 create 还是 resume；Python 侧不调用 `session/trpc-jsonl`，JSONL 的存取全部由用户插件负责。

**seed。**

```text
seed(sessionId, jsonl):
  if jsonl == "":
      throw   // 首轮走 ctx.agents.create()，Python 不再构造 header

  lines = jsonl.split('\n')
  header = JSON.parse(lines[0])
  if header.version != SESSION_FORMAT_VERSION: throw
  events = lines[1:].map(JSON.parse)
  if any(events[i].seq != i): throw

  sessions.set(sessionId, { header, events, inheritedEventCount: 0 })
```

- 实际的 `trpc-session-backend.mjs` 用一个最小 JSONL parser：首行是 header，后续每行一个 event，校验 `seq` 从 0 连续、`header.version` 和 `header.id` 匹配。`scanLog` / `toHeaderLine` / `eventLines` 在 0.2.1 的 package exports 里不能稳定深引用，所以不依赖它们。
- `header.version` 必须等于 runtime 的 `SESSION_FORMAT_VERSION`；不一致直接拒绝，不做隐式迁移。这个常量由 `@deepseek-ai/dsh-session` 提供，Python 侧不需要知道它的值。
- `seed` 时 `inheritedEventCount` 固定为 0：wire JSONL 只带 header 和 events，没有 lineage 信息；`create` 时保留 `options.inheritedEventCount`。
- 空 JSONL 表示首轮，server 走 `ctx.agents.create()`，由 DSH 建 header；`seed()` 只接受非空快照，事件必须从 seq 0 连续。
- `has()` 用于首轮前判断是否有上次残留的 in-memory session，有就 `drop()` 掉，让 DSH 重新创建。
- `seed` 时如果这个 session 还有未关闭的 writer，直接拒绝，不覆盖。
- 除了 `SessionPersistence` 本身，插件还要注册 live routing：`session/event` 把事件 append 到当前 writer，`session/flush` 调 `handle.flush()`，`session/disposed` 调 `handle.close()`。否则 AgentLoop 的事件只会留在 live Session，不会进内存 handle。

**SessionHandle。**

`AgentLoop` 拿到的还是标准 `SessionHandle`，只是底层数组在内存里：

| 方法 | 行为 |
|---|---|
| `read(offset, length)` | 返回 `{ eventState, events }`，`events` 是连续前缀 |
| `append(events)` | 校验 `events[0].seq == session.events.length`，然后 push |
| `flush()` | 空操作；事件已经在内存数组里，`snapshot()` 按需序列化 |
| `close()` | 释放 writer，保留快照直到 `drop()` |

`open(id, 'write')` 时如果已经有 writer，抛 `SessionAlreadyOwnedError`。`TrpcJsonRpcServer` 已经保证一个 session 同时只有一轮，这里是第二道保险。

**snapshot 和 drop。**

- `snapshot(sessionId)` 返回 `{ jsonl }`。`session/trpc-jsonl` 在 `status idle` 后调用它，把本轮结束时的权威快照交给 Python；没有单独的“快照帧”或对账协议。只在 `custom_persistent=False` 时使用。
- Python 侧拿到的 JSONL 直接写进 `Session.state["_trpc_dsh_session"]`，下一轮再随 prompt 发回来。
- `drop(sessionId)` 在 `session/trpc-jsonl` 取完快照后调用，避免内存 Map 越积越大。只在 `custom_persistent=False` 时调用。

**边界。**

| | 官方 JSONL backend | trpc-session-backend |
|---|---|---|
| 建会话 | 在 `$DSH_HOME` 落文件 | 首轮 `ctx.agents.create()`，由 DSH 建 header |
| 输入 | 从 `$DSH_HOME` 读 | 后续轮请求里的 `jsonl` |
| 存储 | 本地文件 | 内存 Map |
| 输出 | 文件 | `snapshot()` |
| 生命周期 | 跨进程 | 一轮 |
| 多副本 | 共享 home / lease | 无共享状态 |

`custom_persistent=True` 时这张表换成用户插件自己的选择：框架不插入 `trpc-session-backend`，也不使用 `snapshot` / `drop`。

第一版刻意不做磁盘、压缩、迁移和跨进程 lease。JSONL 每轮全量传一次，简单但 payload 会随会话变长；后面要做增量，可以在 `session/trpc-prompt` 上加 `baseSeq` + 增量事件，backend 和 client 一起演进。

**用户自管模式（custom_persistent=True）。**

框架不插入 `trpc-session-backend`，也不 disable 官方 `session-persistence-jsonl`。用户在 profile 里提供一个 `SessionPersistence` provider：

```yaml
# $DSH_HOME/profiles/my-agent/cordis.patch.yml
- id: session-persistence-jsonl
  disabled: true          # 两个 SessionPersistence provider 不能同时存在

- insert:
    - id: my-session-persistence
      name: './plugins/my-session-persistence.js'
```

插件实现 DSH 的 `SessionPersistence` seam：

```js
// plugins/my-session-persistence.js
import { SessionPersistence } from '@deepseek-ai/dsh-session-persistence'

export const name = 'my-session-persistence'

class MySessionPersistence extends SessionPersistence {
  // create(header) / open(id, access) / read / append / flush / stat / list
  // 存储键就是 sessionId；框架的 session id 跨轮稳定
}

export function apply(ctx) {
  new MySessionPersistence(ctx)   // super(ctx) 注册成 ctx.sessionPersistence
}
```

框架侧不会调用 `session/trpc-jsonl`，也不会写 `Session.state["_trpc_dsh_session"]`；`session/trpc-prompt` 只带 `contentBlocks` / `cwd` / `meta`。完整时序见 `### 2.3 JSONL 持久化模式`。

参考实现就是本节的 `trpc-session-backend.mjs`：把 `Map<SessionId, MemorySession>` 换成磁盘 / DB / 对象存储；`seed/has/snapshot/closeSession/drop` 是框架托管模式专用的方法，用户插件不需要实现。

`custom_persistent=False` 时，这个插件由框架 patch 注入，用户 profile 不需要手动挂。

`session-projection-cache` 保持启用：它会往 `$DSH_HOME/storages/session_projcache/` 写标题等派生缓存，这是 DSH 自己的缓存，不是 session 权威日志，和 `trpc-session-backend` 的职责不冲突。`custom_persistent=False` 时权威快照仍然只在 `Session.state["_trpc_dsh_session"]`；`True` 时在用户插件自己的存储里。

### trpc-request-context

`trpc-request-context` 解决的是“这一轮请求的业务上下文，怎么让用户 JS 插件拿到”。数据源是 `runner.run_async()` 的 `RunConfig.custom_data`。

```text
┌──────────────────────────────────────────────┐
│ Python 业务                                  │
│                                              │
│ runner.run_async(                            │
│   run_config=RunConfig(                      │
│     custom_data={                            │
│       "tenant": "<json string>",             │
│       "user_token": "token-...",             │
│     }))                                      │
└──────────────────────┬───────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────┐
│ DSHAgent                                     │
│                                              │
│ meta = ctx.run_config.custom_data            │
└──────────────────────┬───────────────────────┘
                       │ session/trpc-prompt
                       │ {sessionId, meta, ...}
                       ▼
┌──────────────────────────────────────────────┐
│ RunSession.start()                           │
│                                              │
│ trpcRequestContext.set({                     │
│   sessionId, meta                            │
│ })                                           │
└──────────────────────┬───────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────┐
│ 用户 JS 插件 / tool                          │
│                                              │
│ sessionId = exec.agent.session.id            │
│ ctx.get('trpcRequestContext')                │
│    .get(sessionId).meta                      │
└──────────────────────────────────────────────┘
```

**Python 侧怎么传。**

```python
import json
from dataclasses import asdict
from dataclasses import dataclass

from trpc_agent_sdk.configs import RunConfig


@dataclass
class TenantContext:
    tenant_id: str
    trace_id: str


run_config = RunConfig(
    custom_data={
        # 业务对象先序列化成 JSON 字符串，插件里再 JSON.parse
        "tenant": json.dumps(
            asdict(TenantContext(tenant_id="tenant-a", trace_id="trace-123")),
            ensure_ascii=False,
        ),
        "user_token": "token-...",
    },
)

async for event in runner.run_async(
    user_id="u1",
    session_id="s1",
    new_message=Content(parts=[Part(text="...")]),
    run_config=run_config,
):
    ...
```

DSHAgent 在 `_prepare_run(ctx)` 里把 `ctx.run_config.custom_data` 原样放进 `session/trpc-prompt` 的 `meta`，不解释 key，只负责搬运。只要求它是可 JSON 序列化的值。

如果默认的 `custom_data` 不够，也可以像 2.2 的例子那样在 `custom_dsh_input` 里直接写 `run_input.meta`，覆盖或补充这里的值。

**JS 侧插件怎么提供。**

`trpc-request-context` 单独做成插件，内部就是一个 `Map<sessionId, RequestContext>`：

```js
export const name = 'trpc-request-context'

export function apply(ctx) {
  const contexts = new Map()

  ctx.provide('trpcRequestContext', {
    set({ sessionId, meta }) {
      contexts.set(sessionId, { sessionId, meta })
    },
    get(sessionId) {
      return contexts.get(sessionId)
    },
    clear(sessionId) {
      contexts.delete(sessionId)
    },
  })
}
```

`RunSession.start()` 在 `agent.followup()` 之前 `set`，在 `dispose()` 里 `clear`。所以工具执行期间一定拿得到，不会读到一个已经结束的 run。

`trpc-request-context` 由框架 patch 注入，用户插件不用自己安装；声明 `inject` 后直接 `ctx.get('trpcRequestContext')`。

**用户 JS 插件怎么用。**

工具插件声明依赖，然后在 `execute(args, exec)` 里用 `exec.agent.session.id` 拿 sessionId：

```js
import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'tenant-tool'
export const inject = ['tools', 'trpcRequestContext']

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'tenant_lookup',
    description: 'Look up a tenant-scoped value.',
    parameters: {
      key: { type: 'string', required: true },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: value }],
    },
    async execute(args, exec) {
      const sessionId = String(exec.agent?.session.id ?? '')
      // 按 sessionId 从 side store 取出本轮 meta
      const request = ctx.get('trpcRequestContext')?.get(sessionId)
      if (!request) throw new Error(`missing request context for ${sessionId}`)

      // meta.tenant 是 Python 侧 json.dumps 的字符串，这里反序列化
      const { tenant_id, trace_id } = JSON.parse(request.meta.tenant ?? '{}')
      return `${tenant_id}/${trace_id}: ${args.key}`
    },
  }))
}
```

policy 插件也按同样的方式读：

```js
export const name = 'tenant-policy'
export const inject = ['tools', 'trpcRequestContext']

export function apply(ctx) {
  ctx.on('tools/pre-execute', (exec) => {
    const sessionId = String(exec.agent?.session.id ?? '')
    // 按 sessionId 从 side store 取出本轮 meta
    const meta = ctx.get('trpcRequestContext')?.get(sessionId)?.meta
    // meta.tenant 是 Python 侧 json.dumps 的字符串，这里反序列化
    const tenant = JSON.parse(meta?.tenant ?? '{}')

    if (tenant.tenant_id !== 'tenant-a') {
      return { kind: 'deny', reason: 'tenant mismatch' }
    }
    return { kind: 'allow' }
  })
}
```

**并发和隔离。**

```text
RunSession("s1") ── set ──► contexts["s1"] = {tenant_id: "a"}
RunSession("s2") ── set ──► contexts["s2"] = {tenant_id: "b"}

tool("s1") ── get("s1") ──► "a"
tool("s2") ── get("s2") ──► "b"
```

- 不要用全局变量或 `process.env` 存 per-session 信息；同一个 dsh 进程里可能同时跑多个 session。
- `TrpcRequestContext` 只保存 `{sessionId, meta}`，不保存 JSONL、模型、agent 等 runtime 状态；runtime 状态由 `RunSession` 自己持有。
- 一个 session 同时只有一轮，`set/clear` 不会和同一 session 的另一轮打架；不同 session 的 key 不同，互不覆盖。
- 缺 context 时用户插件应该 fail closed；尤其是 policy 插件，不要在拿不到 meta 时默认放行。
- meta 可能包含 token 等敏感信息，不要打日志；它只存在内存里，run 结束就 `clear`。

这个机制对应第 4 章的通道 C/D：不是把 metadata 塞进 prompt 或 sessionId，而是用自定义 server 把 per-run `custom_data` 带到 dsh，再按 `sessionId` 放进框架侧的 side store。区别是这里的 store 只在内存里活一轮，不跨进程。

# DeepSeek Harness 调研

## 1. DSH Runtime 生命周期

DSH Python SDK 通过 stdio JSON-RPC 控制一个 dsh 子进程；一个 client 对应一个 runtime，启动和卸载都绑定在这个进程上。`DSH_HOME` 必须显式传入，第一次 `run` / `start_session` / `resume_session` 才真正拉起进程。

```text
┌────────────────────────────── Python 进程 ──────────────────────────────┐
│  HarnessClient / DeepSeekHarness                                        │
│                                                                         │
│   request / response ──┐                                                │
│   notification ────────┤                                                │
│                        ▼                                                │
│                 waiter / subscription registry                          │
│                        ▲                                                │
│   reader thread ◄──────┘  stdout: JSON-RPC                              │
│   stderr thread ◄──────── stderr: 诊断日志                              │
└───────────────────────────────────┬─────────────────────────────────────┘
                                    │ stdio
┌───────────────────────────────────▼─────────────────────────────────────┐
│  dsh runtime：dsh --profile sdk                                         │
│                                                                         │
│   profile / bundles / patches ──► plugin tree                           │
│                                    ├─ agent loop                        │
│                                    ├─ tools / skills / plan / goal      │
│                                    ├─ subagent                          │
│                                    └─ provider adapter / model route    │
│                                                                         │
│   $DSH_HOME/sessions/*.jsonl.zstd                                       │
└─────────────────────────────────────────────────────────────────────────┘
```

`initialize` 和 `close` 放在同一条时间线上：

```text
Python SDK                                      dsh runtime
    │                                                │
    │ 1. Popen(dsh --profile sdk)                    │
    │───────────────────────────────────────────────►│
    │                                                │ 加载 profile / bundles / patches
    │                                                │ 构建 plugin tree
    │ 2. initialize(cwd, provider, model,            │
    │    effort, maxTokens, approvals, userQuestions)│
    │───────────────────────────────────────────────►│
    │                                                │ 校验 adapter / model / effort
    │                                                │ 等 plugin tree settle
    │◄──────────────── serverInfo ───────────────────│
    │                                                │
    │ 3. session/query / prompt / resume             │
    │◄──────────────── session.event ────────────────│
    │                                                │
    │ 4. close()                                     │
    │    ├─ shutdown                                 │
    │    │──────────────────────────────────────────►│ abort lifetime
    │    │                                          │ 关闭 userQuestions
    │    │                                          │ 等待 pending creation / commands
    │    │                                          │ 移除 subscriptions
    │    │                                          │ drain agents / descendants
    │    │                                          │ dispose + flush persistence
    │    │◄──────────────── {} ──────────────────────│ exit 0
    │    ├─ close stdin                              │
    │    ├─ wait(shutdown_timeout)                   │
    │    ├─ terminate() / kill()                     │
    │    └─ fail pending waiters                     │
```

`initialize` 一次生效，决定整个进程的配置边界：

```text
initialize(cwd, provider, model, effort, maxTokens,
           approvalRequests, capabilities.userQuestions)
    │
    ├─ cwd（initialize / trpc-prompt.cwd）──► 新 session 的 header.cwd
    │                                         └─► sandbox workspaceRoot
    │
    ├─ provider / model / effort / maxTokens ──► 进程级 model route
    │                                            （所有 session 共用）
    │
    ├─ approvalRequests ─────────────────► 是否接收 approval/request
    │
    ├─ capabilities.userQuestions ───────► 是否接收 user-question/ask
    │
    └─ profile / patches ────────────────► plugin tree / tools / skills / policy
```

进程级状态和 session 级状态：

```text
┌─────────────────────────── dsh runtime（进程级） ────────────────────────────┐
│                                                                              │
│  DSH_HOME   profile   credentials   settings   env / API key                 │
│  provider / model / effort / maxTokens                                       │
│  initialize.cwd / trpc-prompt.cwd ──► session.header.cwd ──► sandbox root    │
│  plugin / tool / skill / sandbox policy                                      │
│                                                                              │
│   ┌──────────────────┐   ┌──────────────────┐   ┌──────────────────┐         │
│   │ Session A        │   │ Session B        │   │ Session C        │         │
│   │ event log        │   │ event log        │   │ event log        │         │
│   │ working dir      │   │ working dir      │   │ working dir      │         │
│   │ permission       │   │ permission       │   │ permission       │         │
│   │ goal / schedule  │   │ goal / schedule  │   │ goal / schedule  │         │
│   └──────────────────┘   └──────────────────┘   └──────────────────┘         │
│                                                                              │
│  进程级共享 ──► session 隔离 ≠ 租户隔离                                      │
└──────────────────────────────────────────────────────────────────────────────┘
```

`close()` 的降级路径和崩溃路径：

```text
close()
  │
  ├─ shutdown RPC ──► 成功 ──► close stdin ──► wait ──► exit 0
  │
  └─ 超时 / 失败 ──► close stdin
                     │
                     ├─ wait(shutdown_timeout)
                     ├─ terminate()
                     ├─ wait(shutdown_timeout)
                     └─ kill()

进程崩溃 / stdout EOF / reader exception
  │
  ▼
_fail_waiters(TransportClosedError)
  ├─ pending request / subscription 全部失败
  └─ diagnostics: exit code + stderr tail
```

Runtime 生命周期的关键事实：

| 事实 | 说明 |
|---|---|
| 一个进程一份 `DSH_HOME`/model/env/cwd | 所有 session 共享 |
| `initialize` 默认 30s | readiness 和进程级配置边界；失败 close runtime |
| shutdown drain + flush | 在途 turn 会被中断 |
| 没有自动重启 / per-session 控制 | 生命周期由调用方管理 |
| 没有 protocol version negotiation | 版本兼容性由部署方保证 |
| stdout 只走 JSON-RPC | stderr 是诊断日志 |
| runtime wheel 平台受限 | Linux/macOS/Windows x64 |

SDK 没有 per-session close；关 runtime 会影响该 runtime 下所有 session。`shutdown_timeout_seconds` 默认 1s，先 `terminate()`，再超时才 `kill()`。

## 2. DSH Session 机制

dsh 的 Session 是执行和持久化的基本单位：一个 append-only 的 `SessionEvent` log，模型历史由 `deriveMessages()` 推导，不是单独存一份 messages。

```text
用户输入 / 工具调用 / 模型输出
              │
              ▼
┌────────────────────────────────────────────────────┐
│ SessionEvent log（append-only）                    │
│                                                    │
│  turn/start                                        │
│  user/message ──► step/start                       │
│  assistant/message ──► tool/call ──► tool/result   │
│  ... ──► turn/end                                  │
└──────────────────────────┬─────────────────────────┘
                           │ deriveMessages()
                           ▼
                  模型历史 / 工具上下文
```

log 里不只有聊天文本：

```text
SessionEvent
  ├─ surface events ──► 可直接映射成对话事件
  │    system/message, user/message,
  │    assistant/message, tool/result
  │
  └─ log-only events ─► 执行语义，不能丢
       turn/start, step/start, step/end, turn/end,
       assistant/attempt, request/header,
       compaction / plan / goal / permission / todo ...
```

- `assistant/message` 是 settled 结果，不是逐 token 的 delta；`stream` 是事件里的完整流，不是实时推送。
- `user/message` 区分真实用户输入和 dsh 注入的上下文。
- `tool/call` 和 `tool/result` 按 callId 配对；subagent 是 child session，带 `parentSession`。

**结论**：dsh 的执行状态不等于可读聊天记录；只靠消息文本，重建不了工具结构、compaction 边界和 plan/goal 状态。

生命周期：

```text
session/query(sessionId)
        │
        ▼
┌──────────────┐   首次        ┌──────────────────┐
│ no live      │──────────────►│ live agent       │
│ agent        │  create+log   │ + SessionEvent   │
└──────────────┘               └────────┬─────────┘
                                        │ process shutdown / crash
                                        ▼
                                 ┌──────────────────┐
                                 │ persisted log    │
                                 │ $DSH_HOME/...    │
                                 └────────┬─────────┘
                                          │ session/resume
                                          ▼
                                 ┌──────────────────┐
                                 │ live agent       │
                                 │ + repaired turn  │
                                 └──────────────────┘

resume 失败：missing / unreadable / incompatible / occupied
```

创建和恢复不是同一条路：

```text
创建                                     恢复
session/query(sessionId)                 session/resume(sessionId)
        │                                        │
        ▼                                        ▼
getOrCreateSession                       读 persistence log
        │                                        │
        ▼                                        ▼
agents.create(meta.cwd)                  修复未闭合 turn
        │                                        │
        ▼                                        ▼
空 log + 新 agent                        agents.resume(...)
                                                 │
                                                 ▼
                                         不重放历史通知
```

- `session/query` / `session/prompt` 带 `sessionId`，server 懒创建 agent；创建时 `meta.cwd = initialize.cwd`。
- `session/working-directory/get/set` 对未知 session 也会创建 agent，但不会跑模型 turn。
- `session/resume` 需要原 `DSH_HOME`/persistence store；不接受 subagent session，要 resume 它的 root。
- `start_session()` / `run(session_id=...)` 不会 resume；要恢复历史必须显式 `session/resume`。
- sessionId 是任意非空字符串；JSONL 会编码成路径安全的段。
- 没有 session list/stat/delete；没有 per-session close；agent 活到进程 shutdown。

持久化：

```text
session/event ──► append（best-effort）
                       │
                       ▼
                  handle.flush()
                       │
                       ▼
               $DSH_HOME/sessions/*.jsonl.zstd

crash / kill
  │
  ▼
session/resume
  ├─ 截断 torn tail
  ├─ 补 synthetic closers
  │    （缺失的 tool result、step/end、turn/end interrupted）
  └─ 重建 agent
```

- 默认 backend `dsh-session-persistence-jsonl`，root `$DSH_HOME/sessions`，JSONL + zstd。
- `zstd` 是 Zstandard 无损压缩：backend 把 header 和每个 append batch 分别压成独立 zstd frame，拼成 `.jsonl.zstd`，所以 append 不用重压整个文件。`compression: 'none'` 输出纯 `.jsonl`；同一 root 不能混用两种压缩模式。
- 持久化不是 Session 内建：`ctx.sessions` 只存内存，`ctx.sessionPersistence` 是 seam；`dsh-session-persistence-jsonl` 是默认 backend 插件。没有 backend 时 session 只在内存，进程退出就没了，`session/resume` 也不可用。
- 三层的可替换性不同：`ctx.sessions` 是 core，不是 seam，其他插件依赖它的 `SessionEvent` 语义；`ctx.sessionPersistence` 是 seam，可以换 backend；`dsh-session-persistence-jsonl` 是默认 provider，可以替换或 disable。
- 仓库里 shipped 的 `SessionPersistence` backend 只有 `dsh-session-persistence-jsonl`；没有 Redis / PostgreSQL / MySQL 实现。`session-query-sqlite` 是 SQLite FTS5 查询索引，不是 session 存储 backend。
- 旧版曾有 `@deepseek-ai/dsh-session-persistence-sqlite`，已在 v0.1.2-alpha.3 的 JSONL-only 简化中移除；当前版本不会打开或迁移旧 SQLite DB，需要旧版本导出。
- 第三方 backend：`@morlay/session-persistence-rdb` 是真正的 `SessionPersistence` backend，支持 SQLite 和 PostgreSQL（drizzle，发布在 GitHub Packages）；`@amaster.ai/dsh-storage` 是把 session 事件镜像到 MySQL/PostgreSQL/SQLite/SQL Server，JSONL 仍是 authoritative。
- 截至这次搜索，没有找到 Redis 的 `SessionPersistence` backend；`dsh-redis-plugin` 是通用 Redis 服务/工具，不是 session 存储。
- `base`/`sdk` profile 默认挂 `session-persistence-jsonl`，所以正常 SDK 启动会落盘；自定义 profile 可以 disable 或替换这个 row。
- `SessionHandle` 提供 read/append/flush/close；同一 session 单 writer。
- `append` best-effort；`flush` 是 durability barrier。
- `session/stat` / `session/list` 在 persistence seam 有，但 SDK wire 没暴露。

通知：

```text
dsh runtime
   │
   ├─ session.event ───────────► durable event，带 sessionId
   ├─ session.status ──────────► running / idle
   ├─ session.query.completed ─► 命令完成（commandId / finishReason）
   └─ subagent.started/finished► child session 生命周期

client subscription（按 session tree）
   ├─ root events
   ├─ child events
   └─ session/wait：root + managed descendants
```

高层 `Session.run()` 的边界：

```text
session/query ──► prompt receipt（messageId）
                       │
                       ▼
            等 root session.status=idle
                       │
                       ▼
                  RunResult
                       ├─ final_response
                       ├─ finish_reason
                       ├─ events
                       └─ notifications

命令：session/query.completed → RunResult
```

- `messageId` 只是入队 receipt，不是 per-prompt result。
- `turn/end.reason.kind`：`completed` / `max-tokens` / `aborted` / `blocked` / `error` / `interrupted` / `forked`。
- `session.status=idle` 是 root agent 的 idle；`session/wait` 才覆盖 root + descendants。

输入路由：

```text
session/query(input)
        │
        ├─ 第一个 text block 是 /compact|/permission|/plan|/goal
        │        └─► native command
        │              └─► session.query.completed
        │
        └─ 其他 ──► prompt
                     └─► prompt queue ──► turn ──► status idle

content blocks: text + encoded image (png/jpeg/webp/gif)
图片：attachment store → durable reference
客户端不能传任意 file reference
```

- `session/prompt` 是低层入队，不做 slash command 路由。
- `/plan` review 需要 user question answerer；没有 answerer 会报 `NO_PROVIDER`。
- prompt 进队列；同一 session 的多个输入可以排队。

并发：

```text
dsh process
  ├─ Session A: prompt queue ──► turn ──► turn
  ├─ Session B: prompt queue ──► turn
  └─ Session C: idle

不同 session 可以并发
同一 session 按 turn 串行
没有 per-session close
```

- `session.event` 带 `sessionId`；订阅按 session/session tree 过滤。
- 要停止单个 session，只能关整个 runtime 或停止消费事件。
- `session/wait` 等 descendants；高层 `Session.run()` 可能在 root idle 时返回。
- SDK server 没有全局 session 并发上限；`maxParallelToolCalls` 默认 10，是单个 step 的工具并发，不是 session 上限。

Session 自己拥有什么：

```text
┌──────────────── Session ────────────────┐
│ event log / 模型历史                    │
│ 有效工作目录（working-directory/set）   │
│ permission preset / approval policy     │
│ goal / schedule                         │
│ child sessions（subagent）              │
└─────────────────────────────────────────┘

其余资源是进程级：DSH_HOME / model route / env /
cwd→header.cwd→sandbox root / tools / skills
```

- `working-directory/set` 只改有效目录，不改 `header.cwd`，也不改 sandbox root。
- 单进程多 session 只做 session 隔离；租户隔离要拆 runtime。

Session 的标识只有 `SessionId`，没有用户/租户字段：

```text
SessionHeader
  ├─ id
  ├─ createdAt
  ├─ cwd
  ├─ parentSession
  ├─ origin
  ├─ delegationDepth
  └─ agentPreset
  ✗ user / tenant / owner

SessionId 的生成方
  ├─ Python SDK: start_session() / run() ──► session-<uuid4hex>
  ├─ headless: --session-id 或 ────────────► session-<randomUUID()>
  ├─ SessionStore.create(id?) ─────────────► 省略 id 时 session-<counter>（插件/内部）
  └─ SDK server / HarnessClient ───────────► 调用方给什么就用什么（非空字符串）
```

- `SessionId` 是任意非空字符串；JSONL 路径用 `encodeSegment` 转义，防路径穿越，但这不是授权。
- 同一进程内 live store 以 id 为唯一键，重复 id 会拒绝；`ctx.sessions.get/list` 按 id 访问，没有 ACL/owner 检查。
- SDK wire 只要求非空 `sessionId`，不校验调用者身份。
- `user/message` 的 `source.kind='user'` 只是消息来源，不是账号。
- 要用户/租户隔离，只能拆进程/`DSH_HOME`/env/cwd；`SessionId` 只是查找键。

清理与保留：

```text
外部删除操作 ──✗──► dsh session 还在
runtime shutdown ─────────► 释放所有 live agent
out-of-band janitor ──────► 删 $DSH_HOME/sessions
subagent ─────────────────► 不能直接 resume，要 resume root
```

- SDK 没有 delete；没有 per-session close；runtime 重启才释放所有 session。
- dsh 没有 delete API；要删持久化日志只能 out-of-band janitor，或按租户回收整个 `DSH_HOME`。
- 内部有 `AgentHandle.dispose()`：停 loop、unregister agent、移除 session、关 persistence handle；但 handle 是创建方 capability，SDK server 持有，SDK wire 不暴露。
- 所以标准 SDK 不能回收单个 live session；只能 recycle runtime，或自己 patch SDK server/实现自定义 runtime 管理。
- schedule/goal 可以在没有外部请求时驱动 session；没有订阅方时事件可能不会被消费。

看一个实际插件。下面的 `session-admin` 把增删改查挂在一个 Cordis service 上，依赖 live store、persistence 和 query 三个服务；对应的包是 `@deepseek-ai/dsh-session`、`@deepseek-ai/dsh-session-persistence`、`@deepseek-ai/dsh-session-query`。

```yaml
# profile 的 cordis.patch.yml
- insert:
    - id: session-admin
      name: '@acme/dsh-session-admin'
```

```ts
import { Context, Service } from '@deepseek-ai/cordis'
import { SessionId, type Session } from '@deepseek-ai/dsh-session'
import type {} from '@deepseek-ai/dsh-session-persistence'
import type {} from '@deepseek-ai/dsh-session-query'
import { rm } from 'node:fs/promises'

export const name = 'session-admin'
export const inject = ['sessions', 'sessionPersistence', 'sessionQuery']

export default class SessionAdmin extends Service {
  static inject = ['sessions', 'sessionPersistence', 'sessionQuery']

  private readonly detachById = new Map<string, () => void>()

  constructor(ctx: Context) {
    super(ctx, 'sessionAdmin')
  }

  // 增：prepare → enter → announce，和 ctx.sessions.create 内部是同一套事务。
  // 拿 detach 是为了后面能单独删；普通场景直接 ctx.sessions.create 就行。
  create(id: string, cwd: string): Session {
    const sessionId = SessionId(id)
    const session = this.ctx.sessions.prepare(sessionId, { meta: { cwd } })
    const detach = this.ctx.sessions.enter(session)
    try {
      this.ctx.sessions.announce(session)
    } catch (error) {
      detach()
      throw error
    }
    this.ctx.effect(() => detach, `sessionAdmin.create(${id})`)
    this.detachById.set(id, detach)
    return session
  }

  // 查：live store
  getLive(id: string): Session | undefined {
    return this.ctx.sessions.get(SessionId(id))
  }

  listLive(): Session[] {
    return this.ctx.sessions.list()
  }

  // 查：live + persisted，newest first
  async listAll() {
    return this.ctx.sessionQuery.listSessions()
  }

  // 查：完整 event log，不要求 session 是 live
  async readLog(id: string) {
    return this.ctx.sessionQuery.readSession(SessionId(id))
  }

  // 查：持久化元数据
  async stat(id: string) {
    return this.ctx.sessionPersistence.stat(SessionId(id))
  }

  // 改：事件溯源只能 append，不能改历史
  async appendUserMessage(id: string, text: string): Promise<void> {
    const session = this.getLive(id)
    if (session === undefined) throw new Error(`session ${id} is not live`)
    session.append('user/message', {
      role: 'user',
      content: [{ type: 'text', text }],
      source: { kind: 'user' },
    }, { surfaceOp: 'append' })
    await this.ctx.sessions.flush(session)
  }

  // 删：只删本插件创建的 live session
  deleteLive(id: string): boolean {
    const detach = this.detachById.get(id)
    if (detach === undefined) return false
    detach()
    this.detachById.delete(id)
    return true
  }

  // 删持久化：dsh 没有 delete API。这里只是示意 out-of-band 删除产物；
  // 生产环境要确认没有 writer，并清理 backend 的 lease/index，
  // 更稳的做法是实现自定义 SessionPersistence 或外部 janitor。
  async deleteStoredArtifact(id: string): Promise<boolean> {
    const sessionId = SessionId(id)
    if (this.ctx.sessions.get(sessionId) !== undefined) {
      throw new Error('detach the live session first')
    }
    const snapshot = await this.ctx.sessionPersistence.stat(sessionId)
    if (snapshot?.location === undefined) return false
    await rm(snapshot.location.path, { force: true })
    return true
  }
}
```

```text
              live session                         persisted log
增   prepare → enter → announce            session/event → backend write handle
查   ctx.sessions.get/list                 ctx.sessionPersistence.stat/list
                                           ctx.sessionQuery.listSessions/readSession
改   session.append(...) + flush           live append → durable
删   detach disposer                       ✗ 没有 API
                                           out-of-band / 自定义 backend
```

- `prepare` / `enter` / `announce` 是 `ctx.sessions.create` 内部的同一套事务；普通场景直接用 `create`，需要单独 `detach` 时才走低级路径。
- `detach` 只从 live store 移除并触发 `session/disposed`，持久化日志还在；`deleteStoredArtifact` 是 out-of-band 示例，不是受支持的删除 API。
- 不要 `detach` 正在被 agent 驱动的 session；先停 turn/agent，否则它可能拿着已 disposed 的 session 继续跑。
- 普通插件创建 live session 不要调用 `sessionPersistence.create`；持久化 backend 会订阅 `session/event` 自动写。`sessionPersistence.create` 是给自定义 live write path 用的。
- `sessionQuery` 需要挂 `session-query-sqlite` 之类的 backend；没有就退回 `sessionPersistence.stat/list`。
- `append` 不能改历史；surface event 需要合法的 `surfaceOp` 和完整结构，不要手写半成品。
- 冷 session 的写入走 `sessionPersistence.open(id, 'write')` + `handle.append(events)`，事件要连续 `seq`；普通插件不要直接做，交给 agent-loop/resume。
- 只能 `detach` 自己创建的 session；其他插件/agent 创建的 session，公开 API 拿不到它的 detach 句柄。
- 这些是插件层 API；SDK wire 仍然没有 `session/list`、`session/stat`、`delete`。

**调研结论**：dsh session 以 `SessionId` 为唯一标识，event log 是执行真值；持久化和恢复依赖 `DSH_HOME`/persistence store。session 没有用户/租户字段，也没有 per-session close/delete；单进程多 session 只做 session 隔离，不构成租户隔离。`SessionId` 本身不是授权边界：任何拿到 `ctx.sessions` 的插件都能按 id 读写 live session，SDK wire 也不校验调用者身份。

## 3. DSH 插件机制

先讲结论：框架插件和用户插件不是两套运行时，它们都只是 dsh 的 plugin；通过 profile + patch 组合到同一个 dsh 进程里，然后 Python SDK 用 `profile` + `patches` 启动这个进程。

### 一张总图

```text
用户目录 $DSH_HOME/profiles/user-a/
  ├─ package.json
  ├─ cordis.patch.yml
  └─ plugins/user-audit.js

框架目录 /framework/dsh/
  ├─ framework.patch.yml
  └─ plugins/framework-bridge.js

        │ 组合
        ▼
dsh --profile user-a --patch /framework/dsh/framework.patch.yml
        │
        ▼
dsh runtime
  ├─ user-audit
  └─ framework-bridge
        ▲
        │ stdio JSON-RPC
DeepSeekHarness(profile="user-a", patches=(...))
```

落地实现没有单独的 `/framework/dsh/` 目录：`DSHRuntime.init()` 把框架插件复制到 `<profile_dir>/.trpc-agent-XXXX/plugins/`，patch 写在同一临时目录，`destroy()` 时删除；下面的 `/framework/dsh/` 只是调研阶段的示意路径。

### 插件就是一个模块

用户插件：

```js
// $DSH_HOME/profiles/user-a/plugins/user-audit.js
export const name = 'user-audit'
export const inject = ['sessions']

export function apply(ctx) {
  ctx.on('session/event', (session, event) => {
    // 用户自己的逻辑
  })
}
```

框架插件：

```js
// /framework/dsh/plugins/framework-bridge.js
export const name = 'framework-bridge'
export const inject = ['sessions']

export function apply(ctx) {
  ctx.on('session/event', (session, event) => {
    // 转给框架
  })
}
```

插件代码放哪都行，关键是 patch 里要有一行指向它。

### 用户插件怎么配

```text
$DSH_HOME/profiles/user-a/
├─ package.json
├─ cordis.patch.yml
└─ plugins/
   └─ user-audit.js
```

`package.json` 只声明这个 profile 用哪些 bundle：

```json
{
  "name": "dsh-profile-user-a",
  "private": true,
  "dsh": {
    "profile": {
      "bundles": [
        "@deepseek-ai/dsh-base",
        "@deepseek-ai/dsh-sdk-app"
      ]
    }
  }
}
```

`cordis.patch.yml` 插入用户插件：

```yaml
# $DSH_HOME/profiles/user-a/cordis.patch.yml
- insert:
    - id: user-audit
      name: './plugins/user-audit.js'
```

`./plugins/user-audit.js` 是相对这个 patch 文件解析的，所以用户插件留在用户目录。

这个目录里其实不止这两个文件：

```text
$DSH_HOME/profiles/user-a/
├─ package.json          # profile manifest + dependencies
├─ cordis.patch.yml      # 用户 patch 层
├─ cordis.yml            # 空 root，启动时生成
├─ pnpm-workspace.yaml   # pnpm 设置
├─ pnpm-lock.yaml        # dsh plugin add 后生成
├─ compatibility.json    # 可选：插件版本豁免
├─ node_modules/         # dsh plugin add 安装的包
└─ plugins/
   └─ user-audit.js
```

| 文件 | 作用 | 谁维护 |
|---|---|---|
| `package.json` | `dsh.profile.bundles` 有序列表 + `dependencies` | `dsh plugin` 维护 |
| `cordis.patch.yml` | 用户自己的 patch 层 | 用户 |
| `cordis.yml` | 空 root entry list `[]`，所有 patch 从这里开始叠 | 启动器生成，不要手改 |
| `pnpm-workspace.yaml` | `nodeLinker: hoisted`、`autoInstallPeers: false` | 初始化时生成 |
| `pnpm-lock.yaml` | pnpm 依赖锁 | pnpm |
| `compatibility.json` | 精确版本兼容豁免（可选） | Plugin Manager / 手工 |
| `node_modules/` | out-of-tree bundle / plugin 包 | pnpm |
| `plugins/` | 用户自己的插件代码（可选） | 用户 |

`package.json` 初始化时大概是这样：

```json
{
  "name": "dsh-profile-user-a",
  "private": true,
  "dependencies": {},
  "dsh": {
    "profile": {
      "bundles": [
        "@deepseek-ai/dsh-base",
        "@deepseek-ai/dsh-sdk-app"
      ]
    }
  }
}
```

`dependencies` 由 `dsh plugin --profile user-a add <package>` 维护；bundle 包会自动进 `dsh.profile.bundles`，普通依赖只留在 `dependencies`。

`cordis.patch.yml` 初始化时只有：

```yaml
# Your patch layer for this dsh profile...
[]
```

`cordis.yml` 是启动器写的空 root，不要编辑；用户只改 `cordis.patch.yml`。

### 框架插件怎么配

```text
/framework/dsh/
├─ framework.patch.yml
└─ plugins/
   └─ framework-bridge.js
```

```yaml
# /framework/dsh/framework.patch.yml
- insert:
    - id: framework-bridge
      name: './plugins/framework-bridge.js'
      config:
        endpoint: 'http://127.0.0.1:8000'
```

`./plugins/framework-bridge.js` 相对 `framework.patch.yml` 解析，所以框架插件留在框架目录，用户的 profile 不用改。

### 启动时怎么组合

```sh
dsh --profile user-a --patch /framework/dsh/framework.patch.yml
```

```text
bundles: base → sdk-app
  │
  ├─ user-a/cordis.patch.yml       → user-audit
  ├─ $DSH_HOME/cordis.patch.yml    → 无
  └─ --patch framework.patch.yml   → framework-bridge
  ▼
runtime plugins
  ├─ user-audit
  └─ framework-bridge
```

规则很简单：**后面的层覆盖前面的同名 row**。框架用 `--patch`，就是最后一层。

### Python SDK 怎么启动

```python
from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

config = DeepSeekHarnessConfig(
    dsh_home="/data/dsh-home",
    profile="user-a",
    patches=("/framework/dsh/framework.patch.yml",),
    cwd="/workspace/user-a",
)

with DeepSeekHarness(config) as harness:
    session = harness.start_session("user-a-main")
    print(session.run("hello").final_response)
```

对应关系：

```text
DeepSeekHarnessConfig(
    profile="user-a",
    patches=("/framework/dsh/framework.patch.yml",),
)
        │
        ▼
dsh --profile user-a --patch /framework/dsh/framework.patch.yml
        │
        ▼
runtime plugins: user-audit + framework-bridge
        │
        ▼
这个 runtime 里的所有 session 共享同一套插件
```

- `dsh_home` 和 `profile` 都必须显式传到 `DSHConfig`。
- `profile="user-a"` 对应 `$DSH_HOME/profiles/user-a`。
- `patches` 可以传多个，按顺序展开成重复的 `--patch`。
- `start_session()` 本身不创建 Agent；第一次 `run()` 才懒创建（第 2 章）。
- 自定义 profile 不存在时不会自动建；先用 `dsh plugin --profile user-a add <package>` 初始化，或用 `--from-default-profile` 复制模板。

### DSH_HOME 是什么

`dsh_home` 是 dsh 的数据根目录。Python SDK 把它设成子进程的 `DSH_HOME`。

```text
$DSH_HOME/
├─ cordis.patch.yml     # home-level patch，所有 profile 共享
├─ profiles/<name>/     # profile 插件组合
├─ sessions/            # session 的 JSONL.zstd
├─ storages/            # 插件 storage 根目录
├─ cache/               # 附件、模型等缓存
├─ logs/                # startup 诊断日志
├─ .credentials.yaml    # 凭据
└─ .anonymous-user-id   # 匿名身份
```

- 换 `dsh_home` 就换了一整套 profile、session、credentials。
- 同一个 `dsh_home` 的多个 runtime 共享这些数据；不同租户/测试要隔离就传不同目录。
- Python SDK 不会默认用 `~/.dsh`；`DSHConfig.dsh_home` 必须显式传入。

### 如果用户要能覆盖框架默认值

把框架做成 bundle，而不是 `--patch`。

```text
/framework/dsh-bundle/
├─ package.json
├─ cordis.patch.yml
└─ plugins/framework-bridge.js
```

```json
{
  "name": "dsh-framework-bundle",
  "version": "1.0.0",
  "dsh": {
    "bundle": {
      "patch": "./cordis.patch.yml"
    }
  }
}
```

安装到用户 profile：

```sh
dsh plugin --profile user-a add /framework/dsh-bundle
```

SDK 启动就不需要 `patches` 了：

```python
config = DeepSeekHarnessConfig(
    dsh_home="/data/dsh-home",
    profile="user-a",
)
```

两种方式的区别：

```text
--patch:
  bundles → user profile patch → framework patch
                                      ▲
                                  框架最后，框架赢

bundle:
  bundles（base → sdk-app → framework-bundle）→ user profile patch
                                                    ▲
                                                用户最后，用户赢
```

| 框架形态 | 用户能否覆盖 | SDK 启动 |
|---|---|---|
| framework bundle | 能，用户 profile patch 在后面 | `profile="user-a"` |
| framework `--patch` | 不能，框架 patch 在最后 | `profile="user-a", patches=(...)` |

### 一个 runtime 一套插件

```text
runtime A: profile user-a + framework patch
  ├─ user-audit
  └─ framework-bridge

runtime B: profile user-b + framework patch
  ├─ user-b-audit
  └─ framework-bridge
```

- 一个 dsh 进程只能 boot 一个 profile。
- 同一个 runtime 里的所有 session 共享同一套插件。
- 不同用户需要不同用户插件，就起多个 runtime，各自带自己的 profile。

### 只需要记住

| 问题 | 答案 |
|---|---|
| 插件怎么加载 | patch 里 `insert` 一行，指向插件模块 |
| 用户插件放哪 | 用户 profile 目录，`cordis.patch.yml` 自己维护 |
| 框架插件放哪 | `<profile_dir>/.trpc-agent-XXXX/plugins/`，随 runtime 生命周期创建和删除 |
| 框架不改用户文件 | 临时目录通过 `--patch` 注入，不修改用户自己的 `cordis.patch.yml` |
| 用户要能覆盖框架 | 框架做成 bundle，`dsh plugin add` |
| 多个 `--patch` | 可以，重复写，后面的赢 |
| 多个 bundle | 可以，`dsh.profile.bundles` 有序列表 |
| 一个进程几个 profile | 一个 |
| 插件目录自动扫描 | 不会，必须有 patch row |

## 4. DSH 传入自定义信息

结论：**标准 DSH SDK 没有通用 metadata 字段。** `initialize`、`session/prompt`、`session/query` 都只接受固定字段。plugin 能直接拿到的自定义信息只有三类：进程环境、sessionId，以及 session header/cwd。想要真正的 per-session metadata，要么编码进 sessionId，要么在框架侧按 sessionId 存一份 side store，要么改 SDK server。

### 参数面

```text
initialize(cwd, provider, model, reasoningEffort?, maxTokens?,
           approvalRequests?, capabilities.userQuestions?)
  └─ runtime 级

session/query(sessionId, contentBlocks)
  └─ session 级：text + encoded image

session/prompt(sessionId, contentBlocks)
  └─ session 级：text + encoded image

session/resume(sessionId)
session/wait(sessionId)
session/working-directory/get|set(sessionId, path?)
```

| 调用 | 能传的字段 | 作用域 |
|---|---|---|
| `initialize` | cwd、provider、model、effort、maxTokens、approvals、userQuestions | runtime |
| `session/query` / `session/prompt` | sessionId、text/image blocks | session |
| `session/resume` / `session/wait` | sessionId | session |
| `working-directory` | sessionId、path | session |

没有 `metadata`、`user_id`、`tenant_id`、`trace_id` 这类字段。`session/query` 会拒绝除 `sessionId` / `contentBlocks` 之外的 key；`initialize` 的额外字段即使发过去，service 也只读已知字段，不会转给 plugin。

注意 `DeepSeekHarnessConfig.cwd` 和 `runtime_cwd` 不是一回事：前者作为 `initialize.cwd` 写进 `session.header.cwd`，后者只改 dsh 子进程的工作目录。这一段是 SDK 原生配置的调研背景；框架层已经把 `cwd` 收敛掉了：`DSHConfig` 只暴露 `runtime_cwd`，单次会话 cwd 通过 `DSHRunInput.cwd` 控制。

### 通道 A：环境变量 / profile（runtime 级）

```python
from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

config = DeepSeekHarnessConfig(
    dsh_home="/data/dsh-home",
    profile="user-a",
    env={
        "TENANT_ID": "acme",
        "FRAMEWORK_ENDPOINT": "http://127.0.0.1:8000",
    },
)

with DeepSeekHarness(config) as harness:
    harness.start_session("main").run("hello")
```

plugin 里：

```js
export function apply(ctx) {
  const tenant = process.env.TENANT_ID
  const endpoint = process.env.FRAMEWORK_ENDPOINT
  // 注册工具、监听 session/event，或把值放进 plugin 自己的状态
}
```

```text
Python SDK                           dsh runtime
  │                                      │
  │  env { TENANT_ID: "acme" }           │
  ├─────────────────────────────────────►│ process.env.TENANT_ID
  │                                      │
  │  profile / patches                   │
  ├─────────────────────────────────────►│ plugin Config
  │                                      │
  │  cwd                                 │
  ├─────────────────────────────────────►│ session.header.cwd
```

- 作用域是 **runtime**：这个 dsh 进程里所有 session 共享。
- 适合 tenant、框架 endpoint、部署环境这类进程级配置。
- 需要 per-session 不同值时，要么拆多个 runtime，要么用下面的 session 级通道。

### 通道 B：把信息编码进 sessionId（session 级）

```python
session_id = f"{tenant}:{user}:{conversation}"
session = harness.start_session(session_id)
session.run("hello")
```

plugin 里：

```js
ctx.on('session/event', (session, event) => {
  const [tenant, user, conversation] = session.id.split(':')
  // 用这些值做路由、审计、持久化命名
})
```

```text
sessionId = "acme:alice:conv-42"
                │
                ├─ tenant       = "acme"
                ├─ user         = "alice"
                └─ conversation = "conv-42"
```

- 作用域是 **session**：每个 session 可以不一样。
- `SessionId` 在 dsh 里是不解析语义的字符串；plugin 自己约定格式。
- 它不是授权边界：用户可以随便传一个 id 冒充别人。**不要拿 sessionId 做鉴权**。
- 持久化时 JSONL backend 会对 id 做转义；非安全字符会膨胀成 `~XXXX`，长度别太夸张。

### 通道 C：框架侧 side store（session 级）

metadata 不经过 SDK，框架自己按 sessionId 存一份，plugin 用 `session.id` 去查。

```text
┌──────────────────┐
│  tRPC framework  │
│  metadata store  │
│  (Redis/MySQL)   │
└────────┬─────────┘
         │ 1. set(sessionId, metadata)
         │ 2. start_session(sessionId)
         ▼
┌──────────────────┐
│   dsh runtime    │
│   plugin         │
│   get(session.id)│
└──────────────────┘
```

框架侧：

```python
await metadata_store.set(
    "acme:alice:conv-42",
    {"tenant": "acme", "user": "alice", "trace_id": "abc-123"},
)
session = harness.start_session("acme:alice:conv-42")
```

plugin 侧：

```js
async function metaOf(session) {
  return metadataStore.get(session.id)
}

ctx.on('session/event', (session, event) => {
  // 需要时 await metaOf(session)；建议按 sessionId 缓存
})
```

- 作用域是 **session**，而且可以跨 `session/resume`、跨进程保留。
- metadata 本身不经过 SDK wire，所以不需要改 protocol；只需要框架和 plugin 都能访问同一个 store。
- 适合 Redis、MySQL、PostgreSQL 这类已有存储；plugin 的 endpoint 通过 profile patch 或 env 注入。

### 通道 D：改 SDK server（需要 fork/patch）

如果一定要在标准 SDK 调用里带一个真正的 `metadata` 字段，只能改 server。两条路：

```text
路线 1：加 JSON-RPC 方法
  Python client ── session/metadata/set ──► server patch ──► plugin 可读的 store/event

路线 2：让自定义命令可路由
  Python client ── session/query("/meta ...") ──► query-input patch ──► command handler
```

但要注意：**标准 SDK 的 `session/query` 不会路由自定义命令。** `queryCommand()` 只路由四个内置命令：

```ts
// packages/sdk/server/src/query-input.ts
if (builtin === 'compact' && separator === -1) return `/${descriptor.name}`
if (builtin === 'permission' && separator !== -1) return `/${descriptor.name}${rawInput}`
if (builtin === 'plan' || builtin === 'goal') return `/${descriptor.name}${rawInput}`
return undefined   // 其他命令原样当 prompt
```

所以框架注册一个 `/meta` command 之后，SDK 发 `session/query("/meta {...}")` 并不会执行 handler，而是把它当成普通用户消息送给模型。要走 command 路线，得 patch `query-input.ts`，让目标命令也返回一行；或者直接在 `server.ts` 的 `handleRequest` 里加自定义方法，同时改 protocol 类型和 Python 客户端。这不是标准 wire，维护成本要算进去。

### 不可行 / 不推荐

- **`session/query` 加 `metadata` 字段**：server 只认 `sessionId` 和 `contentBlocks`，其余 key 会被拒绝。
- **`initialize` 加自定义字段**：即使 JSON-RPC 不报错，service 也只读已知字段，plugin 拿不到。
- **自定义 `/meta` command 走标准 SDK**：`queryCommand` 只认 compact/permission/plan/goal，其他命令会被当成 prompt 送给模型。
- **把 metadata 拼进 prompt 文本**：默认模型会看到，而且会污染对话历史；除非你接受这个代价，或者再写 message projection 去剥离，成本都不低。
- **拿 sessionId 做鉴权**：id 是调用方自己传的，可以伪造。

### 选型

| 需求 | 推荐通道 | 作用域 |
|---|---|---|
| tenant / endpoint / 部署配置 | `DeepSeekHarnessConfig.env` 或 profile patch | runtime |
| 每个 session 的业务标签 | 编码进 sessionId | session |
| 跨重启保留、字段较多 | 框架 side store，按 sessionId 关联 | session |
| 一定要走 SDK wire 的 metadata | patch SDK server | session |
| 每条消息的 traceId | 标准 SDK 没有；只能 prompt 文本或 patch server | message/turn |
| 安全/鉴权 | 不要依赖 metadata；用独立 runtime + 外部 auth | runtime |

## 5. DSH 定制

用户拿到 Python SDK 后，先要有一个能跑的 profile 目录，SDK 才能拉起 runtime。这一章按“初始化 → 加插件 → 开发插件 → 加第三方依赖 → SDK 拉起”的顺序讲。

### 第一步：初始化 profile

只使用默认 `sdk`、不改配置时，SDK 首次启动会自动生成 profile，不需要手动初始化：

```python
DeepSeekHarness(profile="sdk", dsh_home="/data/dsh-home")
# 首次 start() 时生成 /data/dsh-home/profiles/sdk/
```

要定制的话，先显式初始化，再改文件：

```sh
export DSH_HOME=/data/dsh-home
dsh --profile sdk --dump-default-config >/dev/null
```

生成：

```text
$DSH_HOME/profiles/sdk/
├── package.json          dsh.profile.bundles = [dsh-base, dsh-sdk-app]
├── cordis.yml            空根入口，不要改
├── cordis.patch.yml      用户 patch 层，日常改这个
└── pnpm-workspace.yaml   pnpm 配置，一般不动
```

这一步只写配置，不装包。内置插件都在 runtime exe 里，启动时从安装包解析，不需要进 profile：

```text
runtime exe（302 MB）
  └── /snapshot/node/node_modules/
        ├── @deepseek-ai/dsh-base
        ├── @deepseek-ai/dsh-sdk-app
        ├── @deepseek-ai/dsh-session
        ├── @deepseek-ai/dsh-tool-fs
        └── ...

$DSH_HOME/profiles/sdk/
  └── package.json 只记录 bundle 名字，不复制这些包
```

自定义 profile 用模板创建：

```sh
dsh --profile user-a --from-default-profile sdk --dump-default-config >/dev/null
```

> `--from-default-profile` 是破坏性重置。目标已存在时，`cordis.patch.yml` 和 `node_modules` 都会被删掉。目标不能是内置名字（`sdk`、`sdk-minimal` 等）。

### 第二步：分清三类“包”

```text
① dsh 内置插件
   位置：runtime exe 内部
   使用：不用装，profile 写 bundle 名字或 patch 行即可

② 外部 dsh 插件（官方 / 社区 / 自研）
   位置：profiles/<name>/node_modules/
   安装：dsh plugin add
   挂载：普通插件要 patch insert；bundle 自动进 dsh.profile.bundles

③ 第三方依赖（不是 dsh 插件）
   位置：profiles/<name>/node_modules/
   安装：dsh plugin add
   用途：只给你的插件 import，不会被 dsh 挂载
```

三类的安装和挂载方式不同，下面分开讲。

### 第三步：引入 dsh 已有插件

**内置插件**已经随 runtime 提供，不需要安装。想知道有哪些，直接看组合结果：

```sh
dsh --profile sdk --dump-default-config
```

**外部插件包**用 `dsh plugin add` 安装：

```sh
dsh plugin --profile sdk add @acme/dsh-tool-tenant
```

装完在 `cordis.patch.yml` 里挂载：

```yaml
- insert:
    - id: tenant-tool
      name: '@acme/dsh-tool-tenant'
```

**外部 bundle** 也用它安装，但不需要手写 patch 行：

```sh
dsh plugin --profile sdk add @acme/dsh-team-bundle
```

因为 bundle 声明了 `dsh.bundle.patch`，安装器会自动把它追加到 `dsh.profile.bundles`，它的 patch 层自动生效。

安装后的目录：

```text
$DSH_HOME/profiles/sdk/
├── package.json          dependencies 多了 @acme/...
├── cordis.patch.yml
├── pnpm-lock.yaml        ← 新增
├── node_modules/         ← 新增
│   └── @acme/dsh-tool-tenant/
└── pnpm-workspace.yaml
```

### 第四步：开发自己的插件

**本地文件插件**，最快，适合开发和调试：

```text
$DSH_HOME/profiles/sdk/
├── cordis.patch.yml
└── plugins/
    └── hello-tool.js
```

```js
import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'hello-tool'
export const inject = ['tools']

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'hello',
    description: 'Say hello to someone',
    parameters: {
      who: { type: 'string', required: true },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          message: { type: 'string', required: true },
        },
      },
      render: (_args, value) => [{ type: 'text', text: value.message }],
    },
    async execute(args) {
      return { message: `Hello, ${args.who}!` }
    },
  }))
}
```

```yaml
# $DSH_HOME/profiles/sdk/cordis.patch.yml
- insert:
    - id: hello-tool
      name: './plugins/hello-tool.js'
```

`./plugins/hello-tool.js` 相对 `cordis.patch.yml` 解析。不需要 `dsh plugin add`，也不需要 `node_modules`。

插件里 `import '@deepseek-ai/dsh-tools'` 能解析，是因为 runtime resolution 从 exe 提供内置包。

验证：

```sh
dsh --profile sdk --dump-config | grep -A2 hello-tool
```

**npm 包插件**，适合复用和分发：

```text
@acme/dsh-tool-tenant/
├── package.json
├── src/index.ts
└── lib/index.js
```

```json
{
  "name": "@acme/dsh-tool-tenant",
  "version": "1.0.0",
  "type": "module",
  "main": "lib/index.js",
  "peerDependencies": {
    "@deepseek-ai/cordis": "*",
    "@deepseek-ai/dsh-tools": "*"
  },
  "devDependencies": {
    "@deepseek-ai/cordis": "*",
    "@deepseek-ai/dsh-tools": "*"
  }
}
```

安装：

```sh
dsh plugin --profile sdk add file:/abs/path/to/dsh-tool-tenant
# 已发布到 registry 时
dsh plugin --profile sdk add @acme/dsh-tool-tenant
```

普通插件包还要在 `cordis.patch.yml` 里加一行：

```yaml
- insert:
    - id: tenant-tool
      name: '@acme/dsh-tool-tenant'
```

**bundle** 是“插件 + 默认配置”，包声明了 `dsh.bundle.patch`，安装后自动生效，不需要手写 patch 行。

### 第五步：引入非 dsh 插件的依赖

插件里要用 `axios`、`zod`、`lodash` 这类普通 Node.js 包，直接用 `dsh plugin add` 装到 profile：

```sh
dsh plugin --profile sdk add axios
```

```js
// profiles/sdk/plugins/weather-tool.js
import axios from 'axios'
import { defineTool } from '@deepseek-ai/dsh-tools'
```

安装后：

```text
$DSH_HOME/profiles/sdk/
├── package.json          dependencies 多了 axios
├── pnpm-lock.yaml
└── node_modules/
    ├── axios/            ← 你的插件可以 import
    └── ...
```

如果插件本身是 npm 包，把第三方依赖写进它的 `dependencies`，安装插件时 pnpm 会递归安装：

```json
{
  "name": "@acme/dsh-tool-weather",
  "dependencies": {
    "axios": "^1.7.0"
  },
  "peerDependencies": {
    "@deepseek-ai/cordis": "*",
    "@deepseek-ai/dsh-tools": "*"
  }
}
```

依赖放在哪个字段：

| 依赖类型 | 放哪 | 谁提供 |
|---|---|---|
| 第三方库（`axios`、`zod`） | `dependencies` | pnpm 装到 profile 的 `node_modules` |
| dsh 包（`@deepseek-ai/dsh-tools`） | `peerDependencies` | runtime exe 的 runtime resolution |
| dsh 包的编译/类型 | `devDependencies` | 本地开发时装，运行时不使用 |

不要把 `@deepseek-ai/*` 放进 `dependencies`，否则 profile 里会装第二份，和 exe 里的实例冲突。

### 第六步：通过 SDK 拉起

```python
from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

config = DeepSeekHarnessConfig(
    dsh_home="/data/dsh-home",
    profile="sdk",
    patches=("/data/overrides/tenant-a.yml",),
    cwd="/workspace/user-a",
)

with DeepSeekHarness(config) as harness:
    session = harness.start_session("user-a-main")
    print(session.run("hello").final_response)
```

对应命令行：

```text
dsh --profile sdk --patch /data/overrides/tenant-a.yml
```

- `profile` 原样传给 dsh CLI；不传时默认 `"sdk"`。
- `patches` 会转成绝对路径，按顺序展开成多个 `--patch`。
- `patches` 是调用期 overlay，只影响这一次 runtime，不改 profile 文件。
- 自定义 profile 必须先存在；SDK 不会自动创建非内置 profile。

### 组合顺序

```text
空根
  → profile 的 bundles（base → sdk-app → ...）
  → profiles/user-a/cordis.patch.yml       用户持久 patch
  → $DSH_HOME/cordis.patch.yml             home 级 patch
  → --patch（SDK 的 patches 参数）          调用期 overlay
  ▼
plugin tree
```

后面的层覆盖前面的同名 row。

### 目录全貌

```text
$DSH_HOME/profiles/sdk/
├── package.json          bundles + dependencies        dsh plugin / 用户
├── cordis.yml            空根入口                      启动器生成
├── cordis.patch.yml      用户 patch 层                 用户
├── pnpm-workspace.yaml   hoisted / autoInstallPeers   初始化器
├── pnpm-lock.yaml        依赖锁                         pnpm
├── node_modules/         外部插件和第三方依赖            pnpm
├── .plugin-manager/      plugin manager 日志/状态       plugin manager
├── plugins/              本地插件代码（可选）            用户
└── compatibility.json    版本兼容豁免（可选）            plugin manager / 手工
```

初始化时只有前四个文件。装了外部包才会出现 `pnpm-lock.yaml`、`node_modules/`、`.plugin-manager/`。`plugins/` 是用户自己建的，不是初始化文件。

### `$DSH_HOME` 下哪些目录会自动创建

`initProfile` 只创建 profile 目录。home 下的其他目录要么按需创建，要么由用户手动创建：

| 路径 | 谁创建 | 何时创建 | 不存在时 |
|---|---|---|---|
| `profiles/<name>/` | `initProfile` | 首次启动或 `--from-default-profile` | 自动初始化 |
| `skills/` | 用户 | 手动建目录 | 没有用户技能，启动正常 |
| `attachments/v1/` | `attachment-local` | 第一次存附件 | 不影响启动 |
| `.credentials.yaml` | `credentials-local` | 第一次写凭据 | 视为无凭据 |
| `cache/` | 各插件 | 第一次用缓存 | 不影响启动 |
| session 存储目录 | JSONL 后端 | 第一次持久化 session | 不影响启动 |
| `storages/` | storage 插件 | 第一次写 storage | 不影响启动 |
| `logs/` | 启动器 | 第一次写日志 | 不影响启动 |
| `cordis.patch.yml` | 用户 | 手动 | 跳过 home patch 层 |

全新的 `dsh_home` 启动后，目录大概只有：

```text
$DSH_HOME/
└── profiles/
    └── sdk/
        ├── package.json
        ├── cordis.yml
        ├── cordis.patch.yml
        └── pnpm-workspace.yaml
```

其他目录用到才出现。唯一需要手动建的是 `skills/`：

```sh
mkdir -p "$DSH_HOME/skills/my-skill"
cat > "$DSH_HOME/skills/my-skill/SKILL.md" <<'EOF'
---
name: my-skill
description: ...
---
...
EOF
```

项目级技能放在 `<cwd>/.dsh/skills/`，不需要预先创建 `$DSH_HOME/skills`。

### 常见问题

| 问题 | 说明 |
|---|---|
| SDK 不传 `profile` | 默认 `sdk` |
| 自定义 profile 不存在 | SDK 启动报错，先 `--from-default-profile` 创建 |
| 只用 `dsh plugin add` 创建 profile | 默认只挂 `dsh-base`，没有 `dsh-sdk-app`，SDK 拉不起来 |
| `--from-default-profile` | 破坏性重置，会删掉 `cordis.patch.yml` 和 `node_modules` |
| `--from-default-profile` 目标 | 不能是内置名字（`sdk`、`sdk-minimal` 等） |
| 装了插件但没生效 | 普通插件要 patch insert；只有 bundle 自动挂载 |
| 第三方包不是 dsh 插件 | 正常，`dsh plugin add` 也能装，只是不会被挂载 |
| `patches` 相对路径 | 按当前进程 cwd 解析，建议绝对路径 |
| 一个 runtime 几个 profile | 一个 |
| 同一 `dsh_home` 多 profile | `skills/`、`attachments/`、`.credentials.yaml` 共享，profile 目录独立 |
