# hclaw 技术设计规格书

版本 v0.1.0（seed）· 许可证 MIT · 适用范围：Windows 10/11 x64 与无 AVX 老机型

---

## 1. 文档定位

本文是 hclaw 的实现级规格书，描述**已经落地**的接口、数据结构、状态迁移与失败语义。
凡本文未写的，视为未承诺；凡本文写死的，改动需同步更新单测与本文。

设计目标不是"功能最多"，而是三条硬约束：

1. **不失控**：多 Agent、脚本、UI 改写都要有边界与可观测出口。
2. **可回滚**：任何养成状态都能一键还原，迁移不丢东西。
3. **跑得动**：核心零第三方依赖，老机器、离线环境、无 AVX 都能起。

---

## 2. 分层规格

| 层 | 职责 | 模块 | 对外契约 | 失败行为 |
| --- | --- | --- | --- | --- |
| 交互展示层 | 人机通道 | `ui/server.py` `ui/webview.py` `ui/assets/index.html` | HTTP + SSE | 端口占用则启动失败并报中文原因 |
| 扩展能力层 | 自由度与记忆 | `ext/lua_engine.py` `ext/lua_api.py` `ext/plugins.py` `ext/memory.py` `ext/voice.py` | `hclaw.*` Lua API / Plugin manifest | 缺 lupa 关闭 Lua；缺语音退化为 NullVoice |
| Runtime 适配层 | 后端可替换 | `core/runtime_adapter.py` `protocol/messages.py` | `RuntimeAdapter` 三方法 | 后端异常转 `runtime_error` 事件 |
| 核心调度层 | 编排与管控 | `core/orchestrator.py` `core/policy.py` `core/circuit.py` `core/registry.py` | `dispatch(Envelope) -> TurnResult` | 返回 `blocked` 原因，不抛给调用方 |
| 基础设施层 | 可观测可回滚 | `infra/heartbeat.py` `infra/session.py` `infra/mq.py` `infra/checkpoint.py` | 心跳 / 状态机 / 总线 / 快照 | 非法迁移抛 `SessionError` |

依赖方向严格单向：上层依赖下层的接口，下层不 import 上层。
`app.py` 是唯一装配点，启动顺序写死在 `HclawApp.__init__` 的注释里。

---

## 3. 统一消息协议

### 3.1 `Message`（语义）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `role` | `user / agent / system / tool` | 发出方 |
| `kind` | `text / tool_call / tool_result / event / error` | 语义类型 |
| `content` | str | 正文 |
| `agent_id` | str? | 归属 Agent |
| `tool_name` | str? | 工具名（`tool_*` 时必填） |
| `data` | dict | 附加结构，必须 JSON 可序列化 |

`Message.fingerprint()` 对 `role/kind/content/tool_name/data` 做 SHA-256 取前 16 位，
**不含时间与 id**——这是环路检测的唯一依据，改字段即改检测行为。

### 3.2 `Envelope`（路由）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | str | `env_<12hex>` |
| `session_id` | str | 目标会话 |
| `message` | Message | 载荷 |
| `sender` / `target` | str / str? | 路由两端 |
| `parent_id` | str? | 父信封 |
| `depth` | int | 派生深度，从 0 起，每派生 +1 |
| `trace` | list[str] | 祖先 id 链，供审计 |
| `ts` | float | 时间戳 |

`Envelope.child()` 负责派生：`depth+1`，`trace` 追加自身 id。深度闸直接读这个字段。

### 3.3 终止指令

正则 `!(?P<sid>[A-Za-z0-9_\-]{3,64})!`，匹配正文任意位置。
命中且会话存在 → 立即终止目标会话；会话不存在 → 返回 ERROR，不误伤当前会话。
终止后同一会话再投递 → `blocked = terminated`。

---

## 4. 会话状态机

合法迁移（其余全部抛 `SessionError`）：

| 当前 | 目标 | 触发 |
| --- | --- | --- |
| `idle` | `running` | `start()` |
| `idle` | `paused` | 用户主动挂起 |
| `running` | `paused` | 心跳超时 / 用户挂起 |
| `paused` | `running` | `resume()` |
| `running` | `idle` | 一轮结束 |
| `idle/running/paused` | `terminated` | 用户 / 配额 / 协议 / 一次性回收 |

`terminated` 是终态，不可复活。轮次配额超限时**先终止再抛错**，保证状态与原因一致
（`terminate_reason = "quota"`）。

---

## 5. 调度主流程

`Orchestrator.dispatch(env)` 八步，任一步失败即返回 `TurnResult(blocked=...)`：

| 步 | 检查 | 失败 blocked 值 |
| --- | --- | --- |
| 1 | 会话是否存在 | `no_session` |
| 2 | 是否已终止 | `terminated` |
| 3 | 终止指令解析 | `terminate_miss` / `terminated_by_protocol` |
| 4 | 权限 `agent.chat` | `policy` |
| 5 | 熔断四闸 | `block_loop` / `block_depth` / `block_quota` / `block_open` |
| 6 | 轮次配额 | `turn_quota` |
| 7 | Runtime 推理 | `runtime_error` |
| 8 | 子 Agent 派生（配额内） | 不阻塞，只发事件 |

### 5.1 熔断四闸参数

| 闸 | 参数 | 默认 | 触发条件 |
| --- | --- | --- | --- |
| 环路 | `max_loop_repeats` | 3 | 同指纹在 `window_s=120` 内出现 > N 次 |
| 深度 | `max_depth` | 3 | `Envelope.depth > 3` |
| 子 Agent | `max_subagents_per_session` | 4 | 每会话累计派生数 ≥ 配额 |
| 错误风暴 | `error_streak_limit` | 5 | 连续 ERROR 达阈值 → 打开熔断，`cooldown_s=30` 后半开 |

打开后所有请求返回 `block_open`；半开只放一条，出错立刻再开。`reset()` 清空状态与指纹窗口。

### 5.2 子 Agent 派生约定

- 派生即登记，落库进 `sessions` 与 `registry`，`parent` 指向父会话。
- 默认一次性：本轮结束立即 `terminate("one_shot_recycled")` 并注销，不留悬挂会话。
- 配额按**累计派生数**计（`spawned_total`），会话终止时清零。并发型配额由 `CircuitBreaker._children` 另计。

### 5.3 显式派生子 Agent（`spawn_agent`）

控制台「Agent」页走的不是一次性回收路径，而是把人看得见的那条路：

```
POST /api/agents/spawn {parent, task, role}
  → 配额校验（累计派生 < max_subagents_per_session）
  → 建子会话（meta.parent / meta.task / meta.status=running）
  → 登记 registry + heartbeat，父会话 children 追加
  → asyncio.create_task(_run_child)：子会话自己跑一次 runtime.think
  → 成功：meta.status=done、meta.result=输出、elapsed_ms 计时；
          结果同时 append 到父会话 history（dir=child），并广播 agent.result
  → 失败：meta.status=error，广播 agent.error（不静默）
  → finally：释放并发计数，子会话 idle 驻留（可查、可复盘，不悬挂）
```

`GET /api/agents` 是唯一读口：`agents[]`（id/label/persona/parent/state/status/task/result/turn/children/age_s）+ `quota`。前端据此画层级与配额条，不再猜状态。

### 5.4 Agent 循环（有工具的单轮多步）

单步问答只是兜底；后端支持 `complete(messages)` 时走循环（`loop_capable=True`，目前是 Ollama）：

```
step1  think  → 模型只输出一个 JSON：{"thought","tool","args"}
step2  解析   → tool ∈ spawn | memory_write | final
step3  执行   → spawn：真派生并 await 子 Agent；memory_write：写长期记忆
step4  观察   → 结果回灌成一条 user 消息，进入下一轮
       终止条件：final / 达到 max_agent_steps / 配额拒绝
```

- 每一步都发 `agent.step`（`phase` 取 `tool/observe/final/error`），对话页渲染成「执行轨迹」卡，可折叠；落会话历史 `dir=trace`，刷新后仍在。
- 模型把换行直接写进 JSON 字符串导致 `json.loads` 失败时，`_salvage_answer()` 把正文抠出来，绝不把原始 JSON 甩给用户。
- 单轮最多派生 2 个子 Agent，累计受 `max_subagents_per_session` 限制；被拒会把失败原因回灌给模型，让它改走直接回答。
- `/spawn 角色 | 任务` 是显式入口：不赌模型判断，直接派生再汇总。
- 子 Agent 拿的是独立单次调用（角色 + 任务 + 明确"直接交结果"），不递归开循环，避免深度爆炸。

---

## 6. 权限模型

- 动作名格式：`<域>.<操作>[:<目标>]`，例如 `fs.read:C:\data`、`tool.memory.write`、`agent.spawn`。
- 匹配用 `fnmatch` glob，**deny 优先于 allow**（安全默认）。
- 未命中 allow → `PolicyViolation`，调度层转 ERROR 事件并计入错误风暴。
- `read_roots` 非空时做路径前缀校验，越界同样拒绝。

默认允许：`agent.chat`、`fs.read:*`、`tool.memory.*`、`tool.skill.*`、`ui.patch`。
默认禁止：`tool.shell.dangerous`、`fs.write:C:\Windows`、`net.raw`。

---

## 7. Runtime 适配层

```python
class RuntimeAdapter(Protocol):
    name: str
    def available(self) -> bool: ...
    async def think(self, env: Envelope) -> Reply: ...
    async def cancel(self, session_id: str) -> None: ...
```

`Reply` 携带 `content / kind / data / spawn / done`；`spawn` 是派生请求列表
（`{"role": ..., "task": ...}`），由调度层按配额裁决，后端无权自行创建。

| 后端 | 适用 | 说明 |
| --- | --- | --- |
| `LocalEchoRuntime` | 离线、CI、老机型、无模型 | 确定性应答；识别 `/lua`、`/skill`、`ping` |
| `OllamaRuntime` | 本机模型（默认后端） | `POST /api/chat`（stream=false），零 API Key 全离线 |
| `HermesCliRuntime` | 接 Hermes 工作流 | stdio 行协议，一行一个 JSON |

### 7.1 Ollama 后端规格

| 项 | 默认 | 说明 |
| --- | --- | --- |
| `llm_base_url` | `http://127.0.0.1:11434` | 探活走 `GET /api/tags`（3s 超时） |
| `llm_model` | `qwen2.5:7b-instruct` | 模型缺失时**降级到 Local 并写日志**，不静默 |
| `llm_timeout_s` | 120 | 推理超时上限 |
| `llm_temperature` | 0.7 | 透传给 `options.temperature` |
| 上下文 | 每会话 4 轮 | Runtime 自持滚动窗口，调度层保持无状态 |
| 取消 | 标记短路 | Ollama 无单请求取消接口，终止后该会话后续请求直接返回终止提示 |

请求体：`{model, messages[], stream:false, options:{temperature}}`；
响应取 `message.content`，并把 `eval_count / total_duration` 回填到 `Reply.data` 供 UI 展示耗时。
HTTP 404（模型不存在）→ `RuntimeError`，由调度层转 `runtime_error`。

### 7.2 Hermes 帧格式

```
→ {"id": "env_x", "session": "s_x", "role": "user", "content": "…", "meta": {…}}
← {"id": "env_x", "role": "agent", "content": "…", "kind": "text", "done": true, "spawn": [], "meta": {}}
```

超时 120s，进程无响应抛 `RuntimeError`，由调度层转 `runtime_error`。

---

## 8. qwenpaw 语义记忆

存储为 append-only JSONL，一条一行；`compact()` 重写为当前有效集。

| 字段 | 说明 |
| --- | --- |
| `id` / `text` / `namespace` / `tags` | 标识与分类 |
| `importance` | 0~1，写入时标注 |
| `created_at` / `last_hit` / `hits` | 时间与命中 |
| `source` | `user / lua / agent` |
| `meta` | 附加结构 |

打分（三路可解释）：

```
score = 0.62 * cosine(embed(q), embed(item))
      + 0.23 * 0.5^(age_hour / 72)
      + 0.15 * importance
```

- 向量：特征哈希（512 维，blake2b），中文按 1-gram + 2-gram 切分，英文按词。
- 近重复（余弦 ≥ 0.95，同 namespace）直接命中已有条目，不新增——防"记忆通胀"。
- `decay(floor=0.05)` 淘汰长期未召回的低重要度条目；`importance ≥ 0.8` 永久保留。
- `recall()` 默认返回 ≤ 5 条，禁止整库倾倒进上下文。

### 8.1 记忆后端可切换（`ext/memory_backends.py`）

同一份 JSONL 存储上挂三种实现，接口完全一致（`remember / recall / items_page / forget / purge / decay / stats / summary`）：

| 后端 | 打分 | 适用 |
| --- | --- | --- |
| `qwenpaw`（默认） | 余弦相似 0.62 + 新鲜度 0.23 + 重要度 0.15 | 语义召回，要"真记得" |
| `simple` | 子词重叠 0.7 + 新鲜度 0.2 + 重要度 0.1 | 老机型 / 只要零向量开销 |
| `off` | 不写盘、不召回、不注入 | 隐私敏感 / 演示 |

切换语义：`MemoryService.switch(kind)` 就地重建实现对象，**不丢数据**；`off` 下 `remember` 抛错而不是假装成功。设置页改动会立刻生效并落盘到 `config.json`。

---

## 9. Lua 扩展规格

| API | 签名 | 权限 | 说明 |
| --- | --- | --- | --- |
| `hclaw.log` | `(level, msg)` | — | 宿主日志 |
| `hclaw.version` | 只读字符串 | — | 版本号 |
| `hclaw.fs.read` | `(path) -> string` | `fs.read:<path>` | 强制工作区根内，拦 `..` |
| `hclaw.fs.write` | `(path, data) -> bool` | `fs.write:<path>` | 同上 |
| `hclaw.fs.list` | `(dir) -> table` | `fs.read:<dir>` | 不存在返回空表 |
| `hclaw.memory.write` | `(text, meta?) -> id` | `tool.memory.write` | 默认 namespace `lua` |
| `hclaw.memory.search` | `(q, k) -> table` | `tool.memory.read` | 返回文本列表 |
| `hclaw.tool.call` | `(name, args?) -> table` | `tool.<name>` | 返回 `{ok, result|error}`，权限拒绝走 error 通道 |
| `hclaw.ui.patch` | `(html, meta?) -> bool` | `ui.patch` | 运行时覆盖，临时 |
| `hclaw.agent.spawn` | `(role, task) -> id` | `agent.spawn` | 登记意图，真实派生走调度配额 |
| `hclaw.json.encode/decode` | — | — | UTF-8 安全 |

加载期摘除的全局：`os.execute`、`os.exit`、`os.remove`、`os.rename`、
`io.popen`、`io.open`、`io.lines`、`package.loadlib`、`require`、`dofile`、`loadfile`。

执行语义：每次 `execute()` 在独立线程中跑，超时（默认 3s）即抛 `TimeoutError` 并记审计；
审计项含 `chunk / ms / status`。

---

## 10. 插件规格

```
plugins/<id>/
├── plugin.json   { id, name, version, description, author, entry, ui, enabled, permissions[], skills[] }
├── main.lua      可选，启用时执行一次
├── ui.html       可选，持久化界面覆盖
└── skills/       可选，随插件分发的技能
```

**双轨 UI 是硬边界**：

| 通道 | 生效范围 | 持久 | 回滚方式 |
| --- | --- | --- | --- |
| `ui.patch`（Agent 运行时） | 仅本进程 | 否 | 重启控制台 |
| 插件 `ui.html` | 插件启用期间 | 是 | 停用插件 / 恢复快照 |

启用即写入 `plugin.json.enabled`；卸载仅删目录，不允许静默删除用户数据，
删除前由调用方自行打快照（`PluginLoader.backup()`）。

---

## 11. 检查点规格

```
checkpoints/<tag>/
├── manifest.json    { tag, created_at, version, files[], checksums{} }
└── payload/
    ├── memory.jsonl
    ├── ui-overrides/
    └── state/live.json
```

- 打快照：复制 `sources` 声明的文件/目录 + 可选 live 状态，逐文件记 SHA-256。
- `verify(tag)`：任一文件哈希不符即视为损坏。
- `restore(tag)`：**先校验后回灌**，校验失败直接 `ValueError`，绝不半还原。
- `migrate(tag)`：打包为 `<tag>.hclaw.zip`，换机器解压即续养成。
- `prune(keep)`：只保留最近 N 个。

---

## 12. 控制台接口

除 `/` 与 `/assets/*`，全部要求 `X-HCLaw-Token` 头或 `?token=`，缺失/不符返回 401。

| 方法 | 路径 | 入参 | 出参要点 |
| --- | --- | --- | --- |
| GET | `/` | — | 控制台页面（注入 token） |
| GET | `/api/state` | — | 会话、broker 统计、记忆、UI、绑定信息 |
| POST | `/api/session` | `{persona?}` | `{session}` |
| POST | `/api/chat` | `{session, text}` | `{replies[], blocked, elapsed_ms, text}` |
| POST | `/api/session/action` | `{session, action}` | `pause / resume / terminate` |
| GET | `/api/events` | — | SSE，事件名即 `type` |
| GET | `/api/memory` | `q, k` | `{items[]}` |
| POST | `/api/ui/patch` | `{html, source?}` | 临时覆盖，附持久化提示 |
| POST | `/api/ui/reset` | — | 清空临时覆盖 |
| POST | `/api/snapshot` | — | `{snapshot}` |
| GET | `/api/skills` | — | `{skills[]}` |
| GET | `/api/settings` | — | 主题、后端、模型、配额、网络、路径 |
| POST | `/api/settings` | `{theme?, runtime?, llm_model?, ..., quota?}` | `{applied, notes, settings}`，就地生效并落盘 |
| GET | `/api/agents` | — | `{agents[], roots[], quota}` |
| POST | `/api/agents` | `{label?}` | 新建根 Agent（即会话） |
| POST | `/api/agents/spawn` | `{parent, task, role?}` | `{child, agents}` |
| POST | `/api/agents/stop` | `{agent}` | 终止某个 Agent |
| GET | `/api/session/history` | `session` | `{session, history[]}`，用于刷新后回显 |
| GET | `/api/memory/list` | `limit, namespace?` | `{items[], stats}` |
| POST | `/api/memory` | `{text, importance?, tags?, namespace?}` | `{item}` |
| POST | `/api/memory/delete` | `{id}` | 删除单条 |
| GET | `/api/models` | — | Ollama 可达性与模型清单 |
| POST | `/api/shutdown` | — | 1 秒后退出进程 |

SSE 事件类型：`session.created`、`session.paused`、`session.terminated`、
`turn.begin`、`turn.end`、`agent.spawned`、`agent.result`、`agent.error`、
`circuit.open`、`policy.denied`、`runtime.error`、`quota.exceeded`、
`settings.updated`、`ui.patch`、`ui.reset`。

### 12.1 主题与配置

- 主题 `dark / light / auto` 存 `config.json`，前端即时应用（`data-theme`），`auto` 跟随系统 `prefers-color-scheme`。
- 设置页保存走 `POST /api/settings`：能就地生效的后端/模型/记忆/配额立即重建对象；端口改动需重启（响应里给 note，不假装热更）。
- 配置写盘 `chmod 600`；token 在页面里以占位符 `{{TOKEN}}` 注入，静态资源与首页免鉴权、接口全鉴权。

---

## 13. 启动顺序与数据目录

```
1 配置装载 + 网络校验（0.0.0.0 未显式允许 → 拒绝启动）
2 记忆库（JSONL 懒加载）
3 Lua 宿主 API（注入策略/记忆/UI/派生钩子）
4 插件扫描
5 调度核心（runtime / lua / memory 注入）
6 心跳服务（独立事件循环线程，daemon）
7 检查点存储（把以上状态纳入快照源）
8 控制台 HTTP + WebView
```

数据目录 `%LOCALAPPDATA%\hclaw`：`config.json`（0600）、`memory.jsonl`、
`checkpoints/`、`ui-overrides/`、`plugins/`、`state/`。

---

## 14. 性能与兼容性约束

| 项 | 约束 |
| --- | --- |
| 启动 | 冷启动 < 1.5s（无插件、无快照扫描） |
| 依赖 | 核心仅标准库；`lupa`、`pywebview`、`pyinstaller` 均可选 |
| 老机型 | 打包 spec 排除 `numpy/pandas/scipy/torch/PIL`，避免无 AVX 指令崩溃 |
| 内存 | 单会话历史保留 ≤ 200 条；SSE 订阅队列上限 512 条 |
| 并发 | HTTP 线程池 daemon；调度串行化（`asyncio.Lock`） |
| 端口 | 默认 8787；被占用启动失败并给出明确提示，不静默换端口 |

---

## 15. 里程碑与验收

| 里程碑 | 内容 | 验收标准 |
| --- | --- | --- |
| M0（已完成） | 内核骨架、控制台、记忆、快照、Lua API、插件示例、Ollama 后端、EXE 打包签名 | `unittest` 39 项全绿；`demo` 可见熔断与终止协议；EXE 实测推理 |
| M1 | 真实模型 Runtime（OpenAI 兼容 / Ollama）、Skill 全文注入、工具回路 | 单轮工具调用闭环；技能命中率可量化 |
| M2 | 子 Agent 真并发、通信降噪可视化、插件安装器 | 20 并发下无丢失、无重复投递；事件面板可回放 |
| M3 | EXE 直发、TTS/ASR 自带、养成面板 | 双击即用；快照迁移后行为一致 |

---

## 16. 已知限制（明写，避免误解）

1. `LocalEchoRuntime` 不是模型，只保证链路正确；默认后端是 `ollama`，Local 仅作降级路径。
2. 记忆向量是特征哈希，不是 embedding 模型；语义召回有上限，接真 embedding 只需替换 `_embed()`。
3. Lua 是**进程内**解释器，超时靠线程放弃而非强制中断，恶意脚本仍可能短暂占用 CPU。
4. 子 Agent 默认一次性派生，尚无真并发执行器（M2）。
5. Windows 控制台需 UTF-8（`apply_utf8_console()` 已处理），旧版 cmd 直连可能仍显示乱码。
6. Ollama 后端是**同步阻塞调用**（`asyncio.to_thread`），并发请求多时显存/内存会排队；本地单机场景不构成问题，多用户场景需排队器（M1）。
7. 签名为自签证书，未导入信任的机器仍显示"未知发布者"；这不是 OV/EV 证书。

---

## 17. 打包、签名与发布

| 环节 | 实现 | 约束 |
| --- | --- | --- |
| 打包 | `scripts/hclaw.spec` + `PyInstaller`，单文件 | 入口 `scripts/entry.py`（绝对导入，无参数默认 `serve`） |
| 资源 | `datas` 显式打包 `ui/assets`、`persona/builtin`、`skills`、`plugins` | 运行时经 `hclaw/paths.py` 解析 `_MEIPASS` |
| 瘦身 | `excludes` 排除 numpy/pandas/scipy/torch/PIL/tkinter | 避免无 AVX 机型 Illegal Instruction |
| 签名 | `scripts/sign.ps1`，证书 `CN=minifan, O=minifan`（与 TeacherBox 同一张） | 优先 signtool，缺失时用 `Set-AuthenticodeSignature`；SHA-256 + 时间戳 |
| 信任 | `certs/minifan.cer` + `scripts/install-cert.bat`（Root + TrustedPublisher） | 私钥 pfx 永不入库，`.gitignore` 屏蔽 |
| 发布 | `gh release create v0.1.0`，资产 `hclaw.exe / minifan.cer / 安装证书.bat / SHA256SUMS.txt` | 资产哈希随版本更新 |
