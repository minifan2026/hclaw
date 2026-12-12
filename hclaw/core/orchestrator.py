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


@dataclass
class TurnResult:
    session_id: str
    state: str
    replies: List[Message] = field(default_factory=list)
    blocked: Optional[str] = None
    spawned: List[str] = field(default_factory=list)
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
                           message=Message(role=Role.USER, kind=Kind.TEXT, content=task,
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
                or (sess.persona if not sess.meta.get("parent") else (sess.meta.get("task") or "")[:28]) or sid,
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
    # 主循环
    # ------------------------------------------------------------------
    async def dispatch(self, env: Envelope) -> TurnResult:
        t0 = time.perf_counter()
        sid = env.session_id
        replies: List[Message] = []
        spawned: List[str] = []

        def done(blocked: Optional[str] = None) -> TurnResult:
            return TurnResult(session_id=sid, state=self.sessions.get(sid, Session(id=sid)).state.value,
                              replies=replies, blocked=blocked, spawned=spawned,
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

            # ---- 6. Runtime ----
            try:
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
