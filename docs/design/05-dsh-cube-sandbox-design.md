# DSHAgent CubeSandbox 多租户接入设计

## 背景

当前 DSHAgent 依赖的 dsh-runtime 版本是 0.2.x（`deepseek-harness-sdk 0.2.3a3`）。CubeSandbox 能力是在 DSH 0.1.x 中提供的，但当时只支持在单个 DSH 进程内绑定一个沙箱实例，无法按用户或按 session 路由到不同的 Cube sandbox；到了 0.2.x，原有的 CubeSandbox 插件已经不能运行，因此在当前依赖的 0.2.x 上，DSHAgent 无法支持 CubeSandbox，也无法支持多租户的沙箱。

DSH 0.3.x 把执行环境抽象成了以 `dsh-exec-host` 为核心的能力层：一个 DSH host 进程可以注册多个 execution host，每个 execution host 通过独立的 handle 标识，工具调用可以按 Session 选择不同的 `ToolExecution.host`，再由对应的 provider 把执行请求送到目标执行环境。这个机制为“一个 DSH host 服务多个用户、每个用户或 session 使用独立 Cube sandbox”提供了基础，因此需要将 DSHAgent 的依赖升级到 0.3.x，基于这个机制实现多租户的 CubeSandbox 支持。

同时，session 与 sandbox 的映射不希望写死为一用户一沙箱。默认可以使用 `user_id` 作为 sandbox 的标识，但需要允许业务在 `custom_run_input` 中控制当前 session 要绑定到哪个 sandbox，例如默认取 `user_id`，也允许按业务规则改写为指定的 sandbox_id。

## 方案设计

## 方案细节

## 参考

### `dsh-exec-host` 机制

DSH 0.3 的 `dsh-exec-host` 把“工具在哪个执行环境里运行”拆成了几个独立的角色：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ DSH host 进程                                                              │
│                                                                            │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ sdk-jsonrpc-server                                                 │  │
│  │ - 接收 SDK 的 session/prompt                                       │  │
│  │ - 创建 / 恢复 Session                                              │  │
│  │ - ctx.toolExecHosts.set(session, { host, cwd }) (可以插入在这)     │  │
│  │ - agent.followup(message)                                          │  │
│  └────────────────────────────────────────────────────────────────────┘  │
│                                      │ set(session, { host, cwd })         │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ dsh-tool-exec-host                                                 │  │
│  │ - 保存每个 Session 选择的 execution host 和 cwd                    │  │
│  │ - 给工具调用绑定 ToolExecution.host = { id, cwd }                  │  │
│  └────────────────────────────────────────────────────────────────────┘  │
│                                      │ resolveHost() → exec.host           │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ dsh-tool-fs / dsh-tool-bash                                        │  │
│  │ - 有 exec.host：通过 ctx.execHosts 调远程文件/命令                 │  │
│  │ - 无 exec.host：走本地 ctx.fs / 本地 subprocess                    │  │
│  └────────────────────────────────────────────────────────────────────┘  │
│                                      │ runner(handle, args)                │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ dsh-exec-host registry（ctx.execHosts）                            │  │
│  │ - handle 注册表                                                    │  │
│  │ - 每个 handle 按需缓存 run / copy channel                          │  │
│  │ - auth 握手、run、cancel、copy、帧协议                             │  │
│  └────────────────────────────────────────────────────────────────────┘  │
│                                      │ ExecHostTransport.open()            │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ provider（exec-host-ssh / exec-host-local）                        │  │
│  │ - 负责打开一条到 daemon 的字节 channel                             │  │
│  │ - 负责 daemon 进程的启动与关闭                                     │  │
│  └────────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────────┘
                                      │ stdin/stdout
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 目标执行环境（SSH 机器 / 本机）                                            │
│                                                                            │
│  daemon.js serve --stdio                                                   │
│   - 接收 registry 的 auth / run / cancel / copy                            │
│   - 在 worker thread 中执行工具函数                                        │
│   - 提供 host.fs / host.files / host.exec / host.origin                    │
└────────────────────────────────────────────────────────────────────────────┘
```

#### 启动配置与运行时注册

`dsh-exec-host` 相关插件在 DSH 0.3 中属于实验性能力，SDK 默认 profile 不会加载。profile 里需要显式配置的是**基础插件**，不需要把所有 execution host handle 提前写死。

**启动前：profile / patch 需要加载的插件**

```yaml
- insert:
    - id: exec-host
      name: '@deepseek-ai/dsh-exec-host'
    - id: tool-exec-host
      name: '@deepseek-ai/dsh-tool-exec-host'
      config:
        style: switch
        allowHostSwitch: false
```

以 SSH 视角，还需要一个 SSH provider 插件来提供 transport。官方 `@deepseek-ai/dsh-exec-host-ssh` 的配置行会在插件加载时调用 `ctx.execHosts.register()` 注册一个固定 handle；需要从 SSH 配置发现多台机器时，可用 `@deepseek-ai/dsh-exec-host-ssh-config`。如果要按用户 / Session 在运行时动态产生 handle，则由自有 provider 插件在运行时调用 `ctx.execHosts.register()`，同样不需要在 yml 里写死每个 handle。

```text
启动前必须加载                       作用
──────────────────────────────────────────────────────────
dsh-exec-host                       ctx.execHosts registry
dsh-tool-exec-host                  ctx.toolExecHosts + 工具路由
SSH provider 插件                   提供 SSH transport
                                    （默认 profile 没有这些行）

dsh-tool-fs / dsh-tool-bash         已随 base 加载，声明 host: 'bound'
```

**运行时：注册 handle 与选择 host**

```text
provider 插件 / Host plugin
  │
  ├─ ctx.execHosts.register(
  │    { handle: "ssh-a", displayName: "SSH A" },
  │    transport(host-a))
  │
  └─ ctx.execHosts.register(
       { handle: "ssh-b", displayName: "SSH B" },
       transport(host-b))
                     │
                     ▼
SDK Host plugin（官方 sdk-jsonrpc-server 默认不调用 set，
需要自定义或替换成自己的 Host plugin）
  ├─ session s1 → ctx.toolExecHosts.set(
  │    session_s1, { host: "ssh-a", cwd: "/workspace" })
  └─ session s2 → ctx.toolExecHosts.set(
       session_s2, { host: "ssh-b", cwd: "/workspace" })
                     │
                     ▼
Session 日志写入 workspace-root/change
后续工具调用由 resolveHost() 读取，按 handle 找 transport
```

`ctx.execHosts.register()` 本身是运行时接口，可以动态调用；只是官方 SSH provider 是在插件加载时按 config 调用它。`ctx.toolExecHosts.set()` 要求 handle 已经注册；`dsh-tool-fs` / `dsh-tool-bash` 只有在这些插件加载、handle 注册、Session 选择成功之后，才会按 `ToolExecution.host` 路由。

#### 时序：从 SDK 入口到 Session 结束（以 `dsh-exec-host-ssh` 为例）

```text
   SDK / sdk-jsonrpc-server   dsh-tool-exec-host        registry                  ssh provider              daemon.js (Sandbox 侧)
   │                          │                         │                         │ 已注册 handle:          │
   │                          │                         │                         │ ssh-a / ssh-b           │
   │                          │                         │                         │                         │
   │ [s1] prompt(s1)          │                         │                         │                         │
   │ 创建/恢复 Session s1     │                         │                         │                         │
   │ set(session_s1, {        │                         │                         │                         │
   │   host: "ssh-a",         │                         │                         │                         │
   │   cwd: "/workspace" })   │                         │                         │                         │
   ├─────────────────────────►│                         │                         │                         │
   │                          │ resolveDirectory        │                         │                         │
   │                          │   ("ssh-a", cwd)        │                         │                         │
   │                          ├────────────────────────►│                         │                         │
   │                          │                         │ transport.open("ssh-a") │                         │
   │                          │                         ├────────────────────────►│                         │
   │                          │                         │                         │ 启动 ssh-a + daemon A   │
   │                          │                         │ channel A               │                         │
   │                          │                         │◄────────────────────────┤                         │
   │                          │                         │ auth + run              │                         │
   │                          │                         │   resolveDirectory      │                         │
   │                          │                         ├─────────────────────────┼────────────────────────►│
   │                          │                         │                         │                         │ daemon A
   │                          │                         │ directory               │                         │
   │                          │                         │◄────────────────────────┼─────────────────────────┤
   │                          │ directory               │                         │                         │
   │                          │◄────────────────────────┤                         │                         │
   │ 记录选择                 │                         │                         │                         │
   │◄─────────────────────────┤                         │                         │                         │
   │ workspace-root/change    │                         │                         │                         │
   │ host = "ssh-a"           │                         │                         │                         │
   │                          │                         │                         │                         │
   │ [s2] prompt(s2)          │                         │                         │                         │
   │ 创建/恢复 Session s2     │                         │                         │                         │
   │ set(session_s2, {        │                         │                         │                         │
   │   host: "ssh-b",         │                         │                         │                         │
   │   cwd: "/workspace" })   │                         │                         │                         │
   ├─────────────────────────►│                         │                         │                         │
   │                          │ resolveDirectory        │                         │                         │
   │                          │   ("ssh-b", cwd)        │                         │                         │
   │                          ├────────────────────────►│                         │                         │
   │                          │                         │ transport.open("ssh-b") │                         │
   │                          │                         ├────────────────────────►│                         │
   │                          │                         │                         │ 启动 ssh-b + daemon B   │
   │                          │                         │ channel B               │                         │
   │                          │                         │◄────────────────────────┤                         │
   │                          │                         │ auth + run              │                         │
   │                          │                         │   resolveDirectory      │                         │
   │                          │                         ├─────────────────────────┼────────────────────────►│
   │                          │                         │                         │                         │ daemon B
   │                          │                         │ directory               │                         │
   │                          │                         │◄────────────────────────┼─────────────────────────┤
   │                          │ directory               │                         │                         │
   │                          │◄────────────────────────┤                         │                         │
   │ 记录选择                 │                         │                         │                         │
   │◄─────────────────────────┤                         │                         │                         │
   │ workspace-root/change    │                         │                         │                         │
   │ host = "ssh-b"           │                         │                         │                         │
   │                          │                         │                         │                         │
   │ [s1] tool-call           │                         │                         │                         │
   │ resolveHost(s1)          │                         │                         │                         │
   ├─────────────────────────►│                         │                         │                         │
   │ exec.host = "ssh-a"      │                         │                         │                         │
   │◄─────────────────────────┤                         │                         │                         │
   │ runner("ssh-a", args)    │                         │                         │                         │
   ├──────────────────────────┼────────────────────────►│                         │                         │
   │                          │                         │ 复用 channel A          │                         │
   │                          │                         │ run                     │                         │
   │                          │                         ├─────────────────────────┼────────────────────────►│
   │                          │                         │ run result              │                         │
   │                          │                         │◄────────────────────────┼─────────────────────────┤
   │ tool result              │                         │                         │                         │
   │◄─────────────────────────┼─────────────────────────┤                         │                         │
   │ 写回 Session s1          │                         │                         │                         │
   │                          │                         │                         │                         │
   │ [s2] tool-call           │                         │                         │                         │
   │ resolveHost(s2)          │                         │                         │                         │
   ├─────────────────────────►│                         │                         │                         │
   │ exec.host = "ssh-b"      │                         │                         │                         │
   │◄─────────────────────────┤                         │                         │                         │
   │ runner("ssh-b", args)    │                         │                         │                         │
   ├──────────────────────────┼────────────────────────►│                         │                         │
   │                          │                         │ 复用 channel B          │                         │
   │                          │                         │ run                     │                         │
   │                          │                         ├─────────────────────────┼────────────────────────►│
   │                          │                         │ run result              │                         │
   │                          │                         │◄────────────────────────┼─────────────────────────┤
   │ tool result              │                         │                         │                         │
   │◄─────────────────────────┼─────────────────────────┤                         │                         │
   │ 写回 Session s2          │                         │                         │                         │
   │                          │                         │                         │                         │
   │ s1 / s2 结束             │                         │                         │                         │
   │ 选择保留在日志           │                         │                         │                         │
   │                          │                         │ provider 卸载 /         │                         │
   │                          │                         │ registry dispose        │                         │
   │                          │                         │ channel.close()         │                         │
   │                          │                         ├────────────────────────►│                         │
   │                          │                         │                         │ 终止 ssh-a / ssh-b      │
   │                          │                         │                         │                         │ daemon A / B 退出
```

#### daemon.js 与通信协议

```text
   DSH Runtime 执行侧 (registry)             Sandbox 侧 (daemon.js)
   │ 一个进程服务一条 stdio channel          │
   │ 帧：4 字节大端长度                      │
   │   + node:v8 序列化消息                  │
   │                                         │ 启动：
   │                                         │ node daemon.js serve --stdio
   │                                         │   [--auth-timeout-ms 10000]
   │                                         │   [--ripgrep <path>]
   │                                         │
   │ auth { protocol,                        │
   │   requires, limits }                    │
   ├────────────────────────────────────────►│
   │ { protocol, capabilities,               │
   │   platform, cwd, home, sandbox }        │
   │◄────────────────────────────────────────┤
   │                                         │
   │ run { run, hash,                        │
   │   definition?, args,                    │
   │   sandbox? }                            │
   ├────────────────────────────────────────►│
   │                                         │ 首次携带 definition
   │                                         │   （源码 + methods）
   │                                         │ 后续只带 hash
   │ call { run, method, params }            │
   │   host.origin 反向回调                  │
   │◄────────────────────────────────────────┤
   │ call result                             │
   ├────────────────────────────────────────►│
   │ run result                              │
   │◄────────────────────────────────────────┤
   │                                         │
   │ cancel { run }                          │
   ├────────────────────────────────────────►│
   │                                         │ 中止 worker，
   │                                         │ 清理进程组
   │                                         │
   │ copy / stream / credit                  │
   │◄───────────────────────────────────────►│
   │                                         │ 文件上传 / 下载流式复制
   │                                         │ （带流控）
   │                                         │
   │ part                                    │
   │◄───────────────────────────────────────►│
   │                                         │ 超过 maxFrameBytes 的
   │                                         │ 消息分片 / 重组
```

```text
Sandbox 侧：run 到达 daemon.js
    │
    ▼
daemon.js 主线程（Sandbox 侧）
    │  校验 run 和 hash，把函数源码调度到 worker thread
    ▼
worker thread（node:vm，Sandbox 侧）
    ├─ host.fs       受限文件系统操作
    ├─ host.files    FileSystem 风格文件操作
    ├─ host.exec     在目标环境启动进程并收集输出
    ├─ host.origin   反向 call 到 DSH Runtime 注册的 handler
    └─ host.sandbox  当前 run 的只读 sandbox policy
    │
    │  执行函数源码
    ▼
run result ──► DSH Runtime 执行侧
```

#### 生命周期

```text
                        Session s1 / s2
                        │ 选择 handle "sb-1"
                        ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ DSH registry（已有机制保证）                                             │
│                                                                          │
│ ┌──────────────────────┐    ① 无 channel     ┌──────────────────────┐    │
│ │ channel 缓存         │   ② 断开后新调用    │ transport.open()     │    │
│ │ run 1 条 / copy 另 1 │ ──────────────────► │ 返回 ExecHostChannel │    │
│ │ 建立后多个 run 复用  │ ◄────────────────── │ auth 握手后缓存      │    │
│ └──────────┬───────────┘                     └──────────────────────┘    │
│            │ ② channel 结束 / daemon 退出 / peer close                   │
│            ▼                                                             │
│ ┌──────────────────────┐                                                 │
│ │ 移除 channel         │  不后台新建 channel · 无 heartbeat              │
│ │ 下一次调用回到 ①     │  发送前重试一次 · 已发送 run 不重放             │
│ └──────────────────────┘                                                 │
└────────────────────────────────┬─────────────────────────────────────────┘
                                 │ Provider 实现 transport.open()
                                 ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ Provider 插件（需要自己保证）                                            │
│ transport 里才有实际网络连接（SSH / TCP），DSH 不感知                    │
│                                                                          │
│ open(handle "sb-1")                                                      │
│    ├─ ① 沙箱存在 ───────────────────────────────┐                        │
│    │                                            ▼                        │
│    └─ ③ 不存在 / 被平台销毁 → 创建新沙箱 → 启动新 daemon + channel       │
│                                                                          │
│ channel 结束 / 出错 → ended 上报；close 清理自身进程；不复用已有 daemon  │
└────────────────────────────────┬─────────────────────────────────────────┘
                                 │ stdio channel
                                 ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ 目标沙箱：daemon.js serve --stdio                                        │
│ 1 条 channel = 1 个 daemon                                               │
└──────────────────────────────────────────────────────────────────────────┘
```

- **术语**
  - channel：registry 按 handle 缓存的通道对象；实际网络连接（SSH / TCP）封装在 Provider 的 transport 里，registry 不感知。一个 handle 默认一条 run channel，copy 没有原生实现时才另开一条。
  - channel 结束：Provider 上报的通信通道结束并触发 peer close。SSH provider 下表现为本地 ssh 进程和远端 daemon.js 之间的 stdin/stdout 通道断开。
  - daemon 退出：目标环境里的 daemon.js 进程结束，SSH 下通常表现为 channel 结束。channel 关闭或断开后，如果 daemon 观察到 stdin 关闭或收到终止信号，会收尾后退出；如果网络或 SSH 没有把断开通知到远端，daemon 和子进程可能继续运行，DSH 不监控 daemon 进程。
  - peer close：DSH 在这条 channel 上的协议会话关闭；channel 结束、协议或写错误、取消超时、插件卸载或 registry dispose 都会触发。它会让在途 run 失败，registry 随后移除缓存的 channel。
  - heartbeat：没有。DSH 不主动探测 channel 是否存活，只能等 transport 上报 channel 结束或出错；实际网络连接断开多久被发现，取决于 transport / Provider。
- **Agent 视角：run 执行过程中 channel 断开**
  - 已发出的 run 不重试、不重放，当前工具调用以结果未知错误（EXEC_HOST_OUTCOME_UNKNOWN）失败；远端可能已经执行，同一 channel 上其他在途 run 也会一起失败。
  - Agent 收到的是工具调用失败结果，DSH 不会自动重跑，模型可以自己决定后续是否再调用；channel 被移除后，下一次新调用会重新走 open。
  - 断开发生在 run 发送之前（包括握手阶段）时，当前调用会自动重新 open 一次，新建 channel，不会产生重复副作用。
- **Provider 如何判断沙箱存在 / 不存在**
  - 不是 registry 做的。registry 只保存 handle 对应的 Provider 并缓存 channel，需要时调用 transport.open()；它不查询沙箱平台、不检查沙箱状态，也不监听平台事件。
  - Provider 自己维护 handle 对应的沙箱，在 open() 时确认目标是否可用：存在就启动新 daemon；不存在或被平台销毁就创建新沙箱再启动新 daemon。每次 open 都对应新 daemon，不复用已有 daemon。官方 SSH provider 只通过 SSH 访问已有目标并启动 daemon，不创建机器；沙箱检查和重建需要自有 Provider 实现。
  - Provider 如果能提前感知平台销毁沙箱，可以主动结束 channel，让 registry 走断连清理；普通 open 失败不会自动重试，本次调用失败，下一次新调用才会再试。
