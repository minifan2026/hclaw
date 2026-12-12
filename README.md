# hclaw

**Windows 优先、中文原生的本地化桌面智能体工作台。**

默认不出网、全中文、可回滚养成。核心零第三方依赖，缺增强组件时自动降级而不是崩掉。

![五层架构](docs/architecture.png)

## 现在能跑什么（v0.1.0 · seed）

不是设计稿，是可运行内核：

| 能力 | 状态 | 入口 |
| --- | --- | --- |
| 五层内核 + 统一消息协议 | 可运行 | `python -m hclaw serve` |
| 会话状态机 / 心跳探测 | 可运行 | `idle → running → paused → terminated` |
| 私有终止协议 `!sessionid!` | 可运行 | 对话里直接发 |
| 熔断四闸（环路/深度/配额/错误风暴） | 可运行 + 单测 | `python -m hclaw demo` |
| qwenpaw 语义记忆（本地实现） | 可运行 | `python -m hclaw memory stats` |
| 检查点快照 / 校验 / 回滚 / 迁移 | 可运行 + 单测 | `python -m hclaw snapshot` |
| Windows 控制台 + SSE 动态界面 | 可运行 | 浏览器 / WebView |
| 人格 DSL（中文人设 + 权限声明） | 可运行 | `hclaw/persona/builtin/alo.persona` |
| Lua 扩展 + 插件系统 | 有 lupa 即用 | `python -m hclaw lua "return hclaw.version"` |
| Hermes Runtime 适配 | 适配器就绪 | `runtime: "hermes"` + `HCLAW_HERMES_CMD` |

**还没做**：真实 LLM 后端接入（当前用确定性 `LocalEchoRuntime` 兜底）、
TTS/ASR 模型自带、打包产物签名。这几项在路线图里。

## 快速开始

```powershell
git clone https://github.com/minifan2026/hclaw.git
cd hclaw

python -m hclaw doctor        # 环境自检
python -m hclaw demo          # 离线跑一遍调度/熔断/终止协议
python -m hclaw serve         # 起控制台（默认 127.0.0.1:8787，打印带 token 的地址）
python -m unittest discover -s tests   # 34 项回归
```

可选增强（装不上不影响主流程）：

```powershell
pip install "lupa>=2.0"        # 原生 Lua 扩展
pip install "pywebview>=5.0"   # Edge WebView2 原生窗口，缺失则回落浏览器
```

## 目录

```
hclaw/
├── hclaw/
│   ├── protocol/     # 统一消息协议（Envelope / Message / 终止指令解析）
│   ├── infra/        # 心跳、会话状态机、消息队列、检查点
│   ├── core/         # 调度编排、权限策略、熔断、注册表、Runtime 适配
│   ├── ext/          # Lua 引擎与宿主 API、qwenpaw 记忆、插件、语音
│   ├── ui/           # 控制台 HTTP/SSE 服务、WebView 启动器、前端资源
│   ├── persona/      # 人格 DSL 解析 + 内置人格
│   ├── app.py        # 装配层（启动顺序在注释里写死了）
│   └── cli.py        # 命令行入口
├── skills/           # 中文技能库（core / domain / archive 分层）
├── plugins/          # 插件示例（持久化 UI 覆盖）
├── scripts/          # PyInstaller 打包（含无 AVX 老机型选项）
├── docs/             # 架构规格书 + 示意图
├── tests/            # 标准库 unittest，无 pytest 依赖
└── third_party/      # 上游隔离区与许可登记
```

## 关键机制（细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）

**调度不失控**：一条消息要过四道闸——会话合法性 → 终止协议 → 权限 glob 白名单 → 熔断（环路/深度/子 Agent 配额/错误风暴）。任何一步失败都返回可读中文错误事件，绝不静默吞掉。

**终止是可执行的**：正文里出现 `!<session_id>!` 即立刻终止目标会话，不需要额外 API。

**UI 是双轨的**：Agent 运行时 `ui.patch` 改写只在本次进程有效，重启即还原；要持久就写进插件 `ui.html`，随检查点可回滚。这条边界是刻意的。

**记忆不是聊天记录堆积**：`0.62*相似 + 0.23*新鲜度 + 0.15*重要度` 打分，近重复自动合并，低重要度自动衰减。

**Lua 有边界**：文件访问限制在工作区根内、`..` 直接拒绝、执行有超时、每次调用可审计；`os.execute` / `io.popen` / `package.loadlib` 在加载时被摘掉。

**老机器能跑**：核心纯标准库，不引入 numpy/torch；打包 spec 显式排除科学计算栈，避免无 AVX CPU 上 Illegal Instruction。

## 合规与分发

- 主体协议 MIT；上游组件隔离在 `third_party/`，保留原始版权，核心代码自研。
- 允许自由使用、修改、自用、衍生后开源。
- **禁止**直接售卖未经修改的原始源码。

## 路线图

- **M0（当前）** 内核骨架 + 控制台 + 记忆 + 快照，34 项回归
- **M1** 接入真实模型 Runtime（OpenAI 兼容 / 本地 Ollama），Skill 全文注入与工具回路
- **M2** 子 Agent 真并发 + 通信降噪可视化，Lua 插件市场式安装
- **M3** 打包 EXE 直发、TTS/ASR 自带、养成面板（人格/记忆/技能可视化编辑）
