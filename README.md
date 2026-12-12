# hclaw

<img src="hclaw/ui/assets/logo-256.png" width="76" align="right" />

**Windows 优先、中文原生的本地化桌面智能体工作台。**

默认不出网、全中文、可回滚养成。核心零第三方依赖，缺增强组件时自动降级而不是崩掉。

![五层架构](docs/architecture.png)

## 现在能跑什么（v0.2.1）

不是设计稿，是可运行内核：

| 能力 | 状态 | 入口 |
| --- | --- | --- |
| 五层内核 + 统一消息协议 | 可运行 | `python -m hclaw serve` |
| **本机 Ollama 模型后端** | 可运行（已实测 qwen2.5:7b-instruct） | `hclaw ask "问题" -v` |
| 会话状态机 / 心跳探测 | 可运行 | `idle → running → paused → terminated` |
| 私有终止协议 `!sessionid!` | 可运行 | 对话里直接发 |
| 熔断四闸（环路/深度/配额/错误风暴） | 可运行 + 单测 | `python -m hclaw demo` |
| **Agent 循环：think → 调工具 → 观察 → 再决策** | 可运行 + 单测 | 对话页「执行轨迹」卡 |
| **多 Agent 编排：子 Agent 真实执行并回写父会话** | 可运行 + 单测 | 控制台「Agent」页 / /spawn 角色 \| 任务 |
| **记忆后端三种可切（语义 / 关键词 / 关闭）** | 可运行 + 单测 | 控制台「记忆」「设置」 |
| **控制台设置页（暗/亮/跟随系统、模型、配额）** | 可运行 | 控制台「设置」 |
| 检查点快照 / 校验 / 回滚 / 迁移 | 可运行 + 单测 | `python -m hclaw snapshot` |
| Windows 控制台 + SSE 动态界面 | 可运行 | 浏览器 / WebView |
| 人格 DSL（中文人设 + 权限声明） | 可运行 | `hclaw/persona/builtin/alo.persona` |
| Lua 扩展 + 插件系统 | 有 lupa 即用 | `python -m hclaw lua "return hclaw.version"` |
| Hermes Runtime 适配 | 适配器就绪 | `runtime: "hermes"` + `HCLAW_HERMES_CMD` |

**还没做**：TTS/ASR 自带权重、Agent 的长期常驻调度（现在是派发—执行—回写，不做跨小时驻留）、会话历史落盘（重启后会话与历史不保留，长期记忆保留）。

**后端默认 auto**：启动时探活 Ollama，能用就不降级；探不到会落到本地回显，此时界面顶部有明确提示，回复里也会写「本地回显模式」，不会假装在思考。

### 界面

![对话页（暗色）](docs/ui-chat.png)

| Agent 编排 | 记忆 | 设置 |
| --- | --- | --- |
| ![Agent](docs/ui-agents.png) | ![记忆](docs/ui-memory.png) | ![设置](docs/ui-settings.png) |

浅色主题：`docs/ui-light.png`。

## 下载与签名

到 [Releases](https://github.com/minifan2026/hclaw/releases) 取 `hclaw-0.2.1-win64.exe`。
**双击就直接进控制台**（无参数默认 `serve`），控制台窗口会打印带 token 的完整入口；关窗口或点设置页「退出服务」即退出。

```powershell
.\hclaw-0.2.1-win64.exe doctor                                  # 含 Ollama 探活
.\hclaw-0.2.1-win64.exe ask "用一句话说明默认绑定地址" -v        # 实测 ~2s 出结果
.\hclaw-0.2.1-win64.exe serve --runtime ollama --model qwen2.5:7b-instruct
```

EXE 用与 TeacherBox 相同的代码签名证书（`CN=minifan, O=minifan`，自签）：
`scripts\sign.ps1` 签名、`scripts\install-cert.bat` + `certs\minifan.cer` 导入信任。
**pfx 私钥不入库**，`.gitignore` 已屏蔽 `certs/*.pfx`。

## 快速开始

```powershell
git clone https://github.com/minifan2026/hclaw.git
cd hclaw

python -m hclaw doctor        # 环境自检（Python / 数据目录 / Ollama / Lua）
python -m hclaw ask "你好" -v  # 走完整调度链路问本机模型
python -m hclaw demo          # 离线跑一遍调度/熔断/终止协议
python -m hclaw serve         # 起控制台（默认 127.0.0.1:8787，打印带 token 的地址）
python -m unittest discover -s tests   # 39 项回归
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
├── certs/            # 公共证书 minifan.cer（私钥 pfx 被 gitignore）
├── tests/            # 标准库 unittest，无 pytest 依赖
└── third_party/      # 上游隔离区与许可登记
```

## 关键机制（细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）

**模型后端可插拔**：`local`（零依赖确定性兜底）/ `ollama`（本机模型，零 Key 全离线）/ `hermes`（外部进程）。切换只改配置，调度层不动；Ollama 不可达或模型缺失时自动降级并在日志里说清楚。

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

- **M0（当前）** 内核骨架 + 控制台 + 记忆 + 快照 + **Ollama 接入** + EXE 打包签名，39 项回归
- **M1** OpenAI 兼容后端、Skill 全文注入与工具回路（模型自主选技能、看结果再继续）
- **M2** 子 Agent 真并发 + 通信降噪可视化，Lua 插件安装器
- **M3** TTS/ASR 自带、养成面板（人格/记忆/技能可视化编辑）、自动更新


