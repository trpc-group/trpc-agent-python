## PIC1

```text
直接部署 dsh：
  业务代码 ──► dsh CLI / Web ──► 插件
  （进程、会话、协议、多租户、服务治理都需要自己接）

通过 DSHAgent：
  业务代码 ──► tRPC-Agent 服务 ──► DSHAgent ──► dsh runtime ──► 插件
  （复用 tRPC 服务治理能力，保留 DSH 原生插件生态）
```
```text
绘图说明

请把上方“直接部署 dsh”与“通过 DSHAgent”的对比画成一张横向信息图：左右分栏对比，16:9，浅色背景，扁平化技术架构图风格；使用圆角矩形卡片、简洁线性图标和统一粗细的箭头，中英文混排，所有文字清晰可读，不要出现乱码或多余装饰文字。

【左栏：直接部署 dsh】
标题：“直接部署 dsh”，整体使用灰色 / 橙色，表达这些能力需要业务自己补齐。
从上到下画主链路：
1. 圆角卡片“业务代码”；
2. 向下箭头连接“dsh CLI / Web”（终端和浏览器图标）；
3. 向下箭头连接“DSH 插件”（拼图图标，标注“官方 / 社区 / 业务插件”）。
在主链路右侧或下方，用空心虚线卡片标出需要业务自己接的能力，并用细虚线连到主链路：
- 进程管理
- 会话存储（Redis / MySQL）
- 协议适配（流式 / Cancel / Steering）
- 多租户隔离
- 服务治理（Naming / Tracing / Config）
左栏底部放一句总结：“进程、会话、协议、多租户、服务治理都需要自己接”。

【右栏：通过 DSHAgent】
标题：“通过 DSHAgent”，整体使用蓝色 / 绿色，表达框架承接了服务化和治理能力。
从上到下画主链路：
1. 圆角卡片“业务代码”；
2. 向下箭头连接大容器“tRPC-Agent 服务”，容器内用小标签列出：Runner、SessionService、流式 tRPC Event、AGUI / A2A、Cancel / Steering、Telemetry；
3. 在“tRPC-Agent 服务”容器的右侧紧贴一个独立的“tRPC 服务治理生态插件”分组，用三张彩色小卡片表示，并用双向箭头连接到 tRPC-Agent 服务（不要画进 DSH 子进程内部）：
   - Naming（Polaris）：服务注册发现、路由寻址、负载均衡、熔断限流；
   - Tracing（Galileo / Zhiyan）：全链路 Trace、LLM 调用与工具调用 Span 上报；
   - Config（Rainbow）：配置中心、动态配置下发、灰度与开关管理；
4. 从“tRPC-Agent 服务”向下箭头连接“DSHAgent”适配器卡片，卡片内标注：DSH Python SDK、Runtime 生命周期管理、协议转换（DSH Frame → tRPC Event）、Session 对接与多租户隔离；
5. 箭头旁标注“stdio JSON-RPC”，向下连接“dsh runtime（Node.js 子进程）”大容器。容器内分两层：
   - 上层“框架注入的 DSH 插件”：trpc-jsonrpc-server（流式 / Cancel / Steering）、trpc-session-backend（对接 SessionService）、trpc-request-context（透传每轮 meta）；
   - 下层“DSH 原生插件生态”：官方插件 / 社区插件 / 业务插件（工具、Skill、Sandbox、Model 等），用拼图图标表示。
右栏底部放一句总结：“复用 tRPC 服务治理能力，保留 DSH 原生插件生态”。

【视觉要求】
- 左右两栏等宽，中间用清晰的细分隔线或“VS”标识区分；
- 主链路箭头统一从上到下，使用深色实线；能力依赖和治理插件连接使用虚线；
- 左栏“自建能力”用灰色或橙色虚线空心卡片，右栏“框架能力 / 服务治理能力”用蓝色、绿色、紫色实心或浅色卡片；
- Naming（Polaris）、Tracing（Galileo / Zhiyan）、Config（Rainbow）三个标签必须完整写出，保留括号里的英文名，不要简写或遗漏；
- 不要添加图中未说明的组件、产品 Logo 或大段说明文字；所有文字使用无衬线字体，保证导出后仍然清楚可辨。
```

## PIC2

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
```text
绘图说明

请把上方“DSHAgent 整体架构”的 ASCII 图绘制成一张纵向分层架构图：16:9 或 4:3 均可，浅色背景，扁平化技术架构风格；Python 侧与 Node.js 侧用不同的背景区块区分，层级之间用清晰的箭头连接，中英文混排，所有文字清晰可读，不要出现乱码或多余装饰文字。

【整体结构：从上到下四层】
1. 最上层卡片“tRPC-Agent Runner（Python）”，标注“run_async() / 流式 tRPC Event”；
2. 向下箭头连接“DSHAgent（Python 适配层）”大卡片，卡片内用四行要点列出：
   - DSH Runtime 进程生命周期管理（init() / destroy() 拉起和停止子进程）；
   - 协议转换（DSH Frame → tRPC Event：流式增量、完整响应、工具结果）；
   - Session 状态隔离与 custom_persistent 存储选择；
   - 可用小标签补充：Callbacks、Trace / Metrics 上报；
3. 从“DSHAgent”向下的粗箭头，箭头旁标注“stdio JSON-RPC”，并用小字标出主要方法：initialize、session/trpc-prompt、session/trpc-cancel、session/trpc-steer、session/trpc-jsonl；通知：session.assistant.delta、session.event、session.status；
4. 底层大容器“DSH Runtime（Node.js 子进程）”，容器内从上到下堆叠四个插件卡片：
   - trpc-jsonrpc-server：session/trpc-prompt（首轮 create，后续 resume）、session/trpc-cancel（取消当前 turn）、session/trpc-steer（注入插话 message）、session/trpc-jsonl（获取会话快照）；
   - trpc-session-backend：小字标注“custom_persistent=False 时注入”，负责在内存中构建 / 导出 session，配合 Python 侧 SessionService 存取 JSONL 快照；custom_persistent=True 时不注入，由用户的 DSH SessionPersistence 插件接管；
   - trpc-request-context：把小字标注“每轮 meta（tenant_id / trace_id 等）按 sessionId 隔离保存，供 JS 业务插件读取”；
   - DSH AgentLoop & Plugins：标注“model provider / tool / skill / terminal / sandbox”，旁边可画拼图图标表示官方 / 社区 / 业务插件。

【视觉要求】
- Python 侧（Runner + DSHAgent）用一种主色（如蓝色），Node.js 侧（DSH Runtime 及其插件）用另一种主色（如绿色或橙色），两侧之间用“进程边界”虚线分隔；
- 四个 DSH 插件用并列的内嵌卡片或堆叠卡片表示，明确它们是运行在 DSH Runtime 进程内的插件；
- 主链路箭头从上到下，使用深色实线；与 custom_persistent 相关的条件说明用虚线标签或小角标；
- 保留所有英文方法和插件名称原样，不要简写、不要遗漏 session/trpc-* 前缀和 session.assistant.delta / session.event / session.status 等通知名；
- 不要添加图中未说明的组件、产品 Logo 或大段说明文字。
```

## PIC3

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
```text
绘图说明

请把上方“DSHAgent 处理时序”的 ASCII 图绘制成一张标准时序图（Sequence Diagram）：横向四条生命线，自上而下按时间顺序排列消息；16:9 横向构图，浅色背景，扁平化技术风格，中英文混排，所有文字清晰可读，不要出现乱码或多余装饰文字。

【四条生命线（从左到右）】
1. Runner（Python）：tRPC-Agent Runner，发起 run_async(ctx) 并接收 tRPC Event；
2. DSHAgent（Python）：负责读取 / 写回 Session 状态、构造 DSHRunInput、转换事件（内部可标注 DSHRuntime）；
3. SessionService（Python）：保存 Session.state["_trpc_dsh_session"] 中的 DSH JSONL 快照，可标注 Redis / MySQL / InMemory；
4. DSHProcess（JS）：DSH Runtime 子进程，内部执行 trpc-jsonrpc-server 与 DSH AgentLoop。

【时序步骤（从上到下，按编号或时间顺序画箭头）】
1. Runner -> DSHAgent：调用 run_async(ctx)。
2. DSHAgent -> SessionService：read Session.state；返回 jsonl 字符串，首次为空字符串 ""。此步骤标注“仅 custom_persistent=False”。
3. DSHAgent -> DSHProcess：发送 session/trpc-prompt 请求，请求体中列出字段：sessionId、contentBlocks、jsonl、cwd、meta、model?（jsonl 仅 custom_persistent=False 时携带；sessionId 为 session:app:user:session 形式）。
4. DSHProcess 内部（用自调用箭头或注释框表示）：判断 jsonl 是否为空——为空时 create，非空时 resume；然后调用 agent.followup(input)。custom_persistent=True 时改为检查用户 SessionPersistence 的 stat 决定 create / resume。
5. DSHProcess -> DSHAgent：返回 receipt { messageId }（仅表示请求已接收，不代表完成）。
6. 流式阶段（循环）：DSHProcess -> DSHAgent：session.assistant.delta（文本 / reasoning 流式增量）；DSHAgent -> Runner：Event (partial)。旁边用循环框标注“流式 chunk”。
7. 工具阶段：DSHProcess -> DSHAgent：session.event（assistant/message 完整响应、tool/result 工具结果，对应图中的 tool call/result）；DSHAgent -> Runner：Event (full)。
8. DSHProcess -> DSHAgent：session.status(idle)，表示本轮结束；用小标签标注“finished”。
9. DSHAgent -> DSHProcess：session/trpc-jsonl 请求；DSHProcess -> DSHAgent：返回 { jsonl }；此步骤标注“仅 custom_persistent=False”。
10. DSHAgent -> SessionService：write_state_delta，写入键值对 { "_trpc_dsh_session": jsonl }（通过 Event.state_delta 交给 SessionService 保存）。
11. DSHAgent -> Runner：final response，时序结束。

【视觉要求】
- 四条生命线等距排列，顶部是角色名称和语言标注，生命线用竖直虚线；激活条可用浅色矩形；
- 请求用实线箭头，返回用虚线箭头；不同阶段用不同颜色区分：会话加载（灰）、Prompt 发送（蓝）、流式与工具回传（绿）、快照持久化（橙）；
- 关键条件“仅 custom_persistent=False”必须清晰标在第 2、3、9、10 步附近，避免被理解为所有模式都执行；
- JSON-RPC 方法名和字段名保持英文原样：session/trpc-prompt、session/trpc-jsonl、session.assistant.delta、session.event、session.status、jsonl、cwd、meta、model、messageId、write_state_delta；
- 不要添加图中未说明的额外组件或大段说明文字。
```

