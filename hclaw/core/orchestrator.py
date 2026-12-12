"""调度核心 —— 一条消息从进来到出去，全部要过四道闸。

dispatch 流程：
    1. 会话合法性（存在? 未终止?）
    2. 终止协议（正文含 !sessionid! → 立即终止本轮）
    3. 权限策略（policy.check）
    4. 熔断闸（环路 / 深度 / 子 Agent 配额 / 错误风暴）
    5. 轮次配额
    6. Runtime 推理
    7. 派生子 Agent（受配额限制，用完即回收）
    8. 事件广播（UI 与日志同源）

任何一步失败都返回可读的 ERROR 事件，绝不静默。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..config import Config
from ..infra.mq import Broker
from ..infra.session import Session, SessionError, SessionState
from ..protocol.messages import Envelope, Kind, Message, Role, parse_terminate
from .circuit import CircuitBreaker, Decision
from .policy import Policy, PolicyViolation
from .registry import AgentRegistry, AgentSpec, SkillRegistry
from .runtime_adapter import LocalEchoRuntime, Reply, RuntimeAdapter

# Agent 循环的工具协议：模型每步只吐一个 JSON 对象
LOOP_GUIDE = """
你现在运行在 Agent 循环里（不是单轮问答）。每一步只输出一个 JSON 对象，不要输出 JSON 以外的任何字符：

{"thought": "一句话说明你这一步想干什么", "tool": "<工具名>", "args": {...}}

可用工具只有三个：
1. "spawn" —— 派生一个子 Agent 去独立干活，args 为 {"role": "研究员|执行者|审查者", "task": "具体、自足的子任务"}。
   子 Agent 看不到你的对话上下文，所以 task 必须写全背景。子 Agent 的结果会回给你。
2. "memory_write" —— 把值得长期记住的稳定事实写入本地记忆，args 为 {"text": "...", "importance": 0.0~1.0}。
3. "final" —— 给用户的最终答复，args 为 {"answer": "Markdown 正文"}。

规则：
- 不要为了显摆而派生子 Agent。一个问题能直接答完就直接 final。
- 只有任务确实可以拆成并行或独立部分、或需要另一套视角复查时，才用 spawn；一轮最多派生 2 个。
- 拿到子 Agent 结果后，整合进最终答复，不要原文照搬。
- 不要复述工具协议，不要说"我将调用工具"，直接给 JSON。
"""

_JSON_HINT = ("请只输出一个 JSON 对象，形如 "
              '{"tool":"final","args":{"answer":"..."}}')


def _salvage_answer(text: str) -> str:
    """模型常把换行直接写进 JSON 字符串里导致 json 非法，这里把正文抠出来。"""
    m = re.search(r'"answer"\s*:\s*"([\s\S]*)"\s*\}*\s*$', text)
    if not m:
        return ""
    body = m.group(1)
    body = body.replace("\\r\\n", "\n").replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
    return body.strip()


def _parse_action(raw: str) -> Dict[str, Any]:
    """从模型输出里抠出动作对象；解析失败按 final 处理，绝不吞掉正文。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    candidate = text
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start:end + 1]
    obj = None
    try:
        obj = json.loads(candidate)
    except Exception:  # noqa: BLE001
        obj = None
    if not isinstance(obj, dict):
        salvaged = _salvage_answer(candidate)
        return {"tool": "final", "args": {"answer": salvaged or text}, "raw": text}
    tool = str(obj.get("tool") or obj.get("action") or "final").strip().lower()
    args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
    if tool not in ("spawn", "memory_write", "final"):
        tool = "final"
    if tool == "final":
        answer = args.get("answer") or obj.get("answer") or obj.get("content") or ""
        answer = str(answer).strip() or text
        args["answer"] = answer
    return {"tool": tool, "args": args, "thought": obj.get("thought", ""), "raw": text}


@dataclass
class TurnResult:
    session_id: str
    state: str
    replies: List[Message] = field(default_factory=list)
    blocked: Optional[str] = None
    spawned: List[str] = field(default_factory=list)
    steps: List[Dict[str, Any]] = field(default_factory=list)
    elapsed_ms: float = 0.0

    def text(self) -> str:
        return "\n".join(m.content for m in self.replies if m.content)


class Orchestrator:
    def __init__(
        self,
        config: Optional[Config] = None,
        runtime: Optional[RuntimeAdapter] = None,
        broker: Optional[Broker] = None,
        breaker: Optional[CircuitBreaker] = None,
        registry: Optional[AgentRegistry] = None,
        lua: Any = None,
        memory: Any = None,
    ) -> None:
        self.config = config or Config()
        self.broker = broker or Broker(self.config.quota.mq_rate_limit_per_s)
        self.quota = self.config.quota
        self.breaker = breaker or CircuitBreaker(
            max_loop=self.quota.max_loop_repeats,
            max_depth=self.quota.max_depth,
            max_children=self.quota.max_subagents_per_session,
        )
        skills = SkillRegistry(self.config.skills_dir)
        skills.scan()
        self.registry = registry or AgentRegistry(skills)
        self.runtime = runtime or LocalEchoRuntime(lua=lua)
        self.lua = lua
        self.memory = memory
        self.sessions: Dict[str, Session] = {}
        self.heartbeat: Optional[Any] = None   # 由 app 注入，避免循环依赖
        self.policies: Dict[str, Policy] = {}
        self.spawned_total: Dict[str, int] = {}   # 每会话累计派生子 Agent 数（配额依据）
        self.sinks: List[Any] = []          # 供 UI/日志旁路消费事件（线程安全回调）
        self._lock = asyncio.Lock()
        self._child_tasks: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 会话生命周期
    # ------------------------------------------------------------------
    def create_session(self, persona_id: str = "alo", meta: Optional[Dict] = None) -> Session:
        sid = f"s_{uuid.uuid4().hex[:10]}"
        sess = Session(id=sid, persona=persona_id, meta=dict(meta or {}))
        self.sessions[sid] = sess
        self.registry.register(AgentSpec(id=sid, persona=persona_id, runtime=self.runtime.name))
        self.policies[sid] = Policy(agent_id=sid, max_subagents=self.quota.max_subagents_per_session,
                                    max_turns=self.quota.max_turns_per_session)
        if self.heartbeat:
            self.heartbeat.register(sess)
        self._emit(sid, "session.created", session=sess.to_dict())
        return sess

    def get(self, sid: str) -> Session:
        if sid not in self.sessions:
            raise SessionError(f"会话不存在：{sid}")
        return self.sessions[sid]

    def terminate(self, sid: str, reason: str = "user") -> None:
        sess = self.get(sid)
        sess.terminate(reason)
        self.breaker.reset(sid)
        self.spawned_total.pop(sid, None)
        self.registry.unregister(sid)
        for child in list(self.registry.children_of(sid)):
            self.registry.unregister(child.id)
        if self.heartbeat:
            self.heartbeat.unregister(sid)
        self._emit(sid, "session.terminated", reason=reason)

    def pause(self, sid: str) -> None:
        self.get(sid).pause()
        self._emit(sid, "session.paused")

    def resume(self, sid: str) -> None:
        self.get(sid).resume()
        self._emit(sid, "session.resumed")

    def state_snapshot(self) -> Dict[str, Any]:
        return {
            "runtime": self.runtime.name,
            "persona": self.config.persona,
            "sessions": [s.to_dict() for s in self.sessions.values()],
            "broker": dict(self.broker.stats),
            "skills": len(self.registry.skills.skills),
            "breaker_trips": len(self.breaker.audit),
            "lua": bool(self.lua),
        }

    # ------------------------------------------------------------------
    # 多 Agent：显式派生子 Agent 并真实执行
    # ------------------------------------------------------------------
    async def spawn_agent(self, parent_id: str, task: str, role: str = "helper") -> str:
        """派生一个子 Agent 并把任务真正跑掉。

        与 dispatch 内部的 one-shot 派生不同：这里子 Agent 会留在名册里，
        状态与结果对控制台可见，便于观察"谁在干什么、干完输出了什么"。
        """
        sess = self.get(parent_id)
        task = (task or "").strip()
        if not task:
            raise SessionError("子 Agent 任务为空")
        used = self.spawned_total.get(parent_id, 0)
        if used >= self.quota.max_subagents_per_session:
            raise SessionError(
                f"子 Agent 已达会话配额 {self.quota.max_subagents_per_session}（已用 {used}）")

        child = Session(
            id=f"c_{uuid.uuid4().hex[:8]}",
            persona=role or "helper",
            meta={"parent": parent_id, "task": task, "status": "running", "created": time.time()},
        )
        self.sessions[child.id] = child
        self.registry.register(AgentSpec(id=child.id, persona=child.persona,
                                         runtime=self.runtime.name, parent=parent_id))
        self.breaker.register_child(parent_id, +1)
        sess.children.append(child.id)
        if self.heartbeat:
            self.heartbeat.register(child)
        self.spawned_total[parent_id] = used + 1
        child.start()
        self._emit(parent_id, "agent.spawned", child=child.id, role=child.persona, task=task)

        handle = asyncio.create_task(self._run_child(child, parent_id, task, role))
        self._child_tasks[child.id] = handle
        return child.id

    async def _run_child(self, child: Session, parent_id: str, task: str, role: str) -> None:
        t0 = time.perf_counter()
        try:
            env = Envelope(session_id=child.id,
                           message=Message(
                               role=Role.USER, kind=Kind.TEXT,
                               content=(f"你现在的角色是「{role}」，请独立完成下面这个子任务，"
                                        f"直接交结果，不要反问、不要解释你的过程。\n\n{task}"),
                               data={"role": role, "spawn": True}))
            reply = await self.runtime.think(env)
            result = reply.content
            child.meta["status"] = "done"
            child.meta["result"] = result
            child.meta["elapsed_ms"] = f"{round((time.perf_counter() - t0) * 1000, 1)}"
            self._emit(parent_id, "agent.result", child=child.id, result=result,
                       elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))
            if parent_id in self.sessions:
                self.sessions[parent_id].append(
                    {"ts": time.time(), "dir": "child", "from": child.id, "content": result})
        except Exception as exc:  # noqa: BLE001
            child.meta["status"] = "error"
            child.meta["result"] = f"执行失败：{exc}"
            self._emit(parent_id, "agent.error", child=child.id, detail=str(exc))
        finally:
            self.breaker.register_child(parent_id, -1)
            self._child_tasks.pop(child.id, None)
            try:
                if child.state is not SessionState.TERMINATED:
                    child.idle()
            except SessionError:
                pass

    def agents_payload(self) -> Dict[str, Any]:
        """Agent 视图的唯一数据源：谁在跑、跑了多久、输出什么。"""
        now = time.time()
        rows: List[Dict[str, Any]] = []
        for sid, sess in self.sessions.items():
            parent = sess.meta.get("parent")
            rows.append({
                "id": sid,
                "label": sess.meta.get("label") or sess.meta.get("title")
                or ("hclaw" if not sess.meta.get("parent") else (sess.meta.get("task") or "")[:28]) or sid,
                "persona": sess.persona,
                "parent": parent,
                "state": sess.state.value,
                "status": sess.meta.get("status") or sess.state.value,
                "task": sess.meta.get("task", ""),
                "result": sess.meta.get("result", ""),
                "turn": sess.turn,
                "children": list(sess.children),
                "age_s": round(now - sess.created_at, 1),
                "elapsed_ms": sess.meta.get("elapsed_ms"),
            })
        roots = [sid for sid, s in self.sessions.items() if not s.meta.get("parent")]
        return {
            "ok": True,
            "agents": rows,
            "roots": roots,
            "quota": {
                "max_subagents_per_session": self.quota.max_subagents_per_session,
                "max_depth": self.quota.max_depth,
                "spawned": dict(self.spawned_total),
            },
            "runtime": self.runtime.name,
        }

    # ------------------------------------------------------------------
    # Agent 循环：think → 调用工具 → 观察结果 → 再 think，直到 final
    # ------------------------------------------------------------------
    def _loop_system(self, query: str) -> str:
        base = getattr(self.runtime, "system_prompt", "") or "你是 hclaw 的桌面助手，用简体中文回答。"
        mem = ""
        if self.memory:
            try:
                hits = self.memory.recall(query, k=3)
            except Exception:  # noqa: BLE001
                hits = []
            if hits:
                lines = "\n".join(f"- {h.text}" for h in hits)
                mem = f"\n\n你记得这些（来自长期记忆，可能过时，自行判断）：\n{lines}"
        return base + mem + "\n" + LOOP_GUIDE

    async def _agent_loop(self, sess: Session, env: Envelope) -> tuple[str, List[Dict[str, Any]]]:
        sid = env.session_id
        steps: List[Dict[str, Any]] = []
        guide = self._loop_system(env.message.content)
        messages: List[Dict[str, str]] = [{"role": "system", "content": guide}]
        if hasattr(self.runtime, "history_messages"):
            messages += self.runtime.history_messages(sid)
        messages.append({"role": "user", "content": env.message.content})

        # /spawn 角色 | 任务：显式派生，不赌模型心情（控制台会先看到再汇总）
        forced = ""
        head = env.message.content.strip()
        if head.lower().startswith("/spawn"):
            body = head[6:].strip()
            role, _, task = body.partition("|")
            if task.strip() and role.strip():
                forced = f"{role.strip()}|{task.strip()}"

        max_steps = max(1, int(self.config.quota.max_agent_steps))
        spawned_local: List[str] = []

        def step(i: int, kind: str, title: str, detail: str, **extra: Any) -> None:
            row = {"step": i, "phase": kind, "title": title, "detail": detail, **extra}
            steps.append(row)
            self._emit(sid, "agent.step", turn=sess.turn, **row)

        answer = ""
        for i in range(1, max_steps + 1):
            if i == 1 and forced:
                role, task = forced.split("|", 1)
                action = {"tool": "spawn", "args": {"role": role, "task": task}, "thought": "用户显式要求派生"}
                raw = json.dumps(action, ensure_ascii=False)
            else:
                raw = await self.runtime.complete(messages)
                action = _parse_action(raw)
            thought = (action.get("thought") or "").strip()
            if action["tool"] == "final":
                answer = (action["args"].get("answer") or "").strip() or raw.strip()
                step(i, "final", "给出最终答复", thought or "直接回答，不再调用工具")
                break

            if action["tool"] == "spawn":
                role = str(action["args"].get("role") or "执行者").strip()
                task = str(action["args"].get("task") or "").strip()
                if not task:
                    step(i, "error", "派生失败", "子任务为空，忽略本次工具调用")
                    messages.append({"role": "user", "content": "工具调用缺少 task，请重试或直接 final。"})
                    continue
                step(i, "tool", f"派生子 Agent · {role}", task, tool="spawn", role=role)
                if len(spawned_local) >= 2:
                    messages.append({"role": "user", "content": "本轮已派生 2 个子 Agent，够用了，请直接 final。"})
                    step(i, "error", "派生被拒", "单轮最多 2 个子 Agent")
                    continue
                try:
                    child_id = await self.spawn_agent(sid, task, role)
                except SessionError as exc:
                    step(i, "error", "派生被拒", str(exc))
                    messages.append({"role": "user", "content": f"派生失败：{exc}。请直接 final 回答。"})
                    continue
                spawned_local.append(child_id)
                handle = self._child_tasks.get(child_id)
                if handle is not None:
                    try:
                        await handle
                    except Exception:  # noqa: BLE001
                        pass
                child = self.sessions.get(child_id)
                result = (child.meta.get("result") if child else "") or "（子 Agent 无输出）"
                elapsed = child.meta.get("elapsed_ms") if child else None
                step(i, "observe", f"收到 {child_id} 的结果",
                     (result[:180] + "…") if len(result) > 180 else result,
                     tool="spawn", child=child_id, elapsed_ms=elapsed)
                messages.append({"role": "assistant", "content": raw[:300]})
                messages.append({
                    "role": "user",
                    "content": (f"子 Agent（{role}，{child_id}）返回的结果如下：\n\n{result}\n\n"
                                "请把它的结论吸收进最终答复。如果信息已经足够，就输出 final。"),
                })
                continue

            if action["tool"] == "memory_write":
                text = str(action["args"].get("text") or "").strip()
                imp = action["args"].get("importance", 0.6)
                try:
                    imp = max(0.0, min(1.0, float(imp)))
                except (TypeError, ValueError):
                    imp = 0.6
                if text and self.memory:
                    try:
                        self.memory.remember(text, importance=imp, source="agent")
                        step(i, "tool", "写入长期记忆", text[:120], tool="memory_write")
                    except Exception as exc:  # noqa: BLE001
                        step(i, "error", "写入记忆失败", str(exc))
                else:
                    step(i, "error", "写入记忆失败", "记忆后端未启用或内容为空")
                messages.append({"role": "assistant", "content": raw[:300]})
                messages.append({"role": "user", "content": "记忆已处理。继续：需要的话直接 final。"})
                continue

        if not answer:
            # 步数用尽仍未 final：拿最后动作的正文兜底，不允许空回复
            answer = (action["args"].get("answer") if action else "") or "（本轮已达到最大步数仍未收敛，请换个说法再试，或在设置里调大最大步数。）"
            step(max_steps, "error", "步数用尽", f"达到 max_agent_steps={max_steps}")

        if hasattr(self.runtime, "remember_turn"):
            try:
                self.runtime.remember_turn(sid, env.message.content, answer)
            except Exception:  # noqa: BLE001
                pass
        return answer, steps

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    async def dispatch(self, env: Envelope) -> TurnResult:
        t0 = time.perf_counter()
        sid = env.session_id
        replies: List[Message] = []
        spawned: List[str] = []
        steps_out: List[Dict[str, Any]] = []

        def done(blocked: Optional[str] = None) -> TurnResult:
            return TurnResult(session_id=sid, state=self.sessions.get(sid, Session(id=sid)).state.value,
                              replies=replies, blocked=blocked, spawned=spawned,
                              steps=steps_out,
                              elapsed_ms=round((time.perf_counter() - t0) * 1000, 2))

        # ---- 1. 会话合法性 ----
        if sid not in self.sessions:
            replies.append(Message(role=Role.SYSTEM, kind=Kind.ERROR, content=f"会话不存在：{sid}"))
            return done("no_session")
        sess = self.sessions[sid]
        if sess.state is SessionState.TERMINATED:
            replies.append(Message(role=Role.SYSTEM, kind=Kind.ERROR,
                                   content=f"会话已终止（{sess.terminate_reason}），拒绝继续处理。"))
            return done("terminated")

        # ---- 2. 终止协议 ----
        target_sid = parse_terminate(env.message.content)
        if target_sid:
            if target_sid not in self.sessions:
                replies.append(Message(role=Role.SYSTEM, kind=Kind.ERROR,
                                       content=f"终止指令指向的会话不存在：{target_sid}"))
                return done("terminate_miss")
            self.terminate(target_sid, "terminate_protocol")
            replies.append(Message(role=Role.SYSTEM, kind=Kind.EVENT,
                                   content=f"已按私有终止协议终止会话 {target_sid}"))
            return done("terminated_by_protocol")

        async with self._lock:
            # ---- 3. 权限 ----
            policy = self.policies.get(sid) or Policy(agent_id=sid)
            try:
                policy.check("agent.chat")
            except PolicyViolation as exc:
                self._emit(sid, "policy.denied", detail=str(exc))
                replies.append(Message(role=Role.SYSTEM, kind=Kind.ERROR, content=str(exc)))
                self.breaker.record_error(sid)
                return done("policy")

            # ---- 4. 熔断 ----
            decision = self.breaker.check(
                sid, env.depth, env.message.fingerprint(), spawning=bool(env.message.data.get("spawn"))
            )
            if decision is not Decision.ALLOW:
                self._emit(sid, "circuit.open", decision=decision.value, session=sess.to_dict())
                replies.append(Message(
                    role=Role.SYSTEM, kind=Kind.ERROR,
                    content={
                        Decision.BLOCK_LOOP: "检测到重复推理环路，已熔断本轮。请改写请求或终止会话。",
                        Decision.BLOCK_DEPTH: f"子 Agent 派生深度超过 {self.breaker.max_depth} 层，已拒绝。",
                        Decision.BLOCK_QUOTA: f"子 Agent 数量超过配额 {self.breaker.max_children}，已拒绝派生。",
                        Decision.BLOCK_OPEN: "熔断器处于打开状态（连续错误过多），冷却后自动半开。",
                    }.get(decision, decision.value),
                ))
                return done(decision.value)

            # ---- 5. 轮次配额 ----
            try:
                sess.count_turn(policy.max_turns)
            except SessionError as exc:
                replies.append(Message(role=Role.SYSTEM, kind=Kind.ERROR, content=str(exc)))
                self._emit(sid, "quota.exceeded", detail=str(exc))
                return done("turn_quota")

            if sess.state is SessionState.IDLE:
                sess.start()
            if sess.state is SessionState.PAUSED:
                replies.append(Message(role=Role.SYSTEM, kind=Kind.EVENT,
                                       content="会话处于暂停态，已暂存本轮请求。"))
                return done("paused")

            sess.beat()
            self._emit(sid, "turn.begin", turn=sess.turn)

            # ---- 6. Runtime：有 complete() 且开启循环就走 Agent 循环，否则单步 ----
            loop_on = (self.config.agent_loop and getattr(self.runtime, "loop_capable", False))
            try:
                if loop_on:
                    answer, steps = await self._agent_loop(sess, env)
                    steps_out = steps
                    spawned = [c for c in sess.children if c in self.sessions]
                    reply = Reply(content=answer, data={"loop_steps": len(steps)})
                else:
                    reply = await self.runtime.think(env)
            except Exception as exc:  # noqa: BLE001
                self.breaker.record_error(sid)
                self._emit(sid, "runtime.error", detail=str(exc))
                replies.append(Message(role=Role.SYSTEM, kind=Kind.ERROR,
                                       content=f"Runtime 执行失败：{exc}"))
                return done("runtime_error")

            self.breaker.record_ok(sid)
            msg = reply.to_message(sid)
            replies.append(msg)
            sess.append({"ts": time.time(), "dir": "in", "content": env.message.content})
            if steps_out:
                sess.append({"ts": time.time(), "dir": "trace", "steps": steps_out})
            sess.append({"ts": time.time(), "dir": "out", "content": msg.content})

            # ---- 7. 子 Agent 派生（累计配额 + 即时回收）----
            for req in reply.spawn:
                if self.spawned_total.get(sid, 0) >= self.quota.max_subagents_per_session:
                    replies.append(Message(role=Role.SYSTEM, kind=Kind.EVENT,
                                           content=f"子 Agent 已达配额 {self.quota.max_subagents_per_session}，忽略派生请求。"))
                    break
                self.spawned_total[sid] = self.spawned_total.get(sid, 0) + 1
                child = Session(id=f"c_{uuid.uuid4().hex[:8]}", persona=req.get("role", "helper"),
                                meta={"parent": sid, "task": req.get("task", "")})
                self.sessions[child.id] = child
                self.registry.register(AgentSpec(id=child.id, persona=child.persona, parent=sid))
                self.breaker.register_child(sid, +1)
                sess.children.append(child.id)
                spawned.append(child.id)
                self._emit(sid, "agent.spawned", child=child.id, task=child.meta.get("task"))
                # 用完即回收：子会话不驻留，避免悬挂
                child.terminate("one_shot_recycled")
                self.sessions.pop(child.id, None)
                self.registry.unregister(child.id)
                self.breaker.register_child(sid, -1)

            if sess.state is SessionState.RUNNING:
                sess.idle()
            self._emit(sid, "turn.end", turn=sess.turn, blocked=None)
            return done()

    def _emit(self, sid: str, kind: str, **fields: Any) -> None:
        self.broker.publish_event(f"session:{sid}", kind, session_id=sid, **fields)
        self.broker.publish_event("hclaw.events", kind, skip_dedup=True, session_id=sid, **fields)
        payload = {"type": kind, "session_id": sid, "ts": time.time(), **fields}
        for sink in list(self.sinks):
            try:
                sink(payload)
            except Exception:  # noqa: BLE001
                continue
