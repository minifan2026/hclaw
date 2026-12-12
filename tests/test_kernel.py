"""内核行为测试：状态机、熔断、调度、终止协议。

原则：这些行为是产品的"承诺"，必须可回归。测试用标准库 unittest，
不引入 pytest，保证老机器 `python -m unittest` 就能跑。
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path

from hclaw.config import Config
from hclaw.core.circuit import CircuitBreaker, Decision
from hclaw.core.orchestrator import Orchestrator
from hclaw.core.registry import SkillRegistry
from hclaw.core.runtime_adapter import LocalEchoRuntime, Reply
from hclaw.infra.session import Session, SessionError, SessionState
from hclaw.protocol.messages import Envelope, Kind, Message, Role, parse_terminate


def make_orch(**kwargs) -> Orchestrator:
    cfg = Config()
    cfg.quota.max_loop_repeats = 3
    return Orchestrator(config=cfg, runtime=LocalEchoRuntime(), **kwargs)


class TestSessionStateMachine(unittest.TestCase):
    def test_legal_path(self):
        s = Session(id="s1")
        s.start(); s.pause(); s.resume(); s.idle(); s.terminate()
        self.assertIs(s.state, SessionState.TERMINATED)

    def test_illegal_transition_raises(self):
        s = Session(id="s2")
        s.terminate()
        with self.assertRaises(SessionError):
            s.start()

    def test_turn_quota_terminates(self):
        s = Session(id="s3")
        for _ in range(3):
            s.count_turn(3)
        with self.assertRaises(SessionError):
            s.count_turn(3)
        self.assertIs(s.state, SessionState.TERMINATED)
        self.assertEqual(s.terminate_reason, "quota")


class TestCircuitBreaker(unittest.TestCase):
    def test_loop_trips(self):
        cb = CircuitBreaker(max_loop=2)
        fp = "abc"
        self.assertEqual(cb.check("s", 0, fp), Decision.ALLOW)
        self.assertEqual(cb.check("s", 0, fp), Decision.ALLOW)
        self.assertEqual(cb.check("s", 0, fp), Decision.BLOCK_LOOP)

    def test_depth_and_quota(self):
        cb = CircuitBreaker(max_depth=2, max_children=1)
        self.assertEqual(cb.check("s", 5, "x"), Decision.BLOCK_DEPTH)
        cb.register_child("s", +1)
        self.assertEqual(cb.check("s", 0, "y", spawning=True), Decision.BLOCK_QUOTA)

    def test_error_storm_opens(self):
        cb = CircuitBreaker(error_streak_limit=2, cooldown_s=0.01)
        cb.record_error("s"); cb.record_error("s")
        self.assertEqual(cb.check("s", 0, "z"), Decision.BLOCK_OPEN)
        self.assertGreater(cb.audit[-1]["trips"], 0)

    def test_reset_clears(self):
        cb = CircuitBreaker(max_loop=1)
        cb.check("s", 0, "f"); cb.check("s", 0, "f")
        cb.reset("s")
        self.assertEqual(cb.check("s", 0, "f"), Decision.ALLOW)


class TestTerminateProtocol(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_terminate("停一下 !s_abc123!"), "s_abc123")
        self.assertIsNone(parse_terminate("普通消息"))
        self.assertIsNone(parse_terminate("!a!"))


class TestOrchestrator(unittest.TestCase):
    def test_dispatch_and_terminate(self):
        orch = make_orch()
        sess = orch.create_session("alo")
        env = Envelope(session_id=sess.id, message=Message(role=Role.USER, content="ping"))
        r = asyncio.run(orch.dispatch(env))
        self.assertIsNone(r.blocked)
        self.assertIn("pong", r.text())
        self.assertEqual(orch.sessions[sess.id].turn, 1)

        term = Envelope(session_id=sess.id, message=Message(
            role=Role.USER, content=f"停 !{sess.id}!"))
        r2 = asyncio.run(orch.dispatch(term))
        self.assertEqual(r2.blocked, "terminated_by_protocol")
        self.assertIs(orch.sessions[sess.id].state, SessionState.TERMINATED)

        r3 = asyncio.run(orch.dispatch(env))
        self.assertEqual(r3.blocked, "terminated")

    def test_unknown_session(self):
        orch = make_orch()
        r = asyncio.run(orch.dispatch(Envelope(
            session_id="ghost", message=Message(role=Role.USER, content="hi"))))
        self.assertEqual(r.blocked, "no_session")

    def test_spawn_quota(self):
        class Spawner:
            name = "spawner"
            def available(self): return True
            async def think(self, env):
                return Reply(content="派活", spawn=[{"role": "helper", "task": f"t{i}"} for i in range(6)])
            async def cancel(self, sid): pass

        cfg = Config()
        cfg.quota.max_subagents_per_session = 2
        orch = Orchestrator(config=cfg, runtime=Spawner())
        sess = orch.create_session()
        r = asyncio.run(orch.dispatch(Envelope(
            session_id=sess.id, message=Message(role=Role.USER, content="并行"))))
        self.assertEqual(len(r.spawned), 2)
        self.assertIn("配额", r.text())

    def test_payload_is_json_serializable(self):
        env = Envelope(session_id="s", message=Message(role=Role.USER, content="hi"))
        import json
        json.dumps(env.to_dict(), ensure_ascii=False)


class TestBroker(unittest.TestCase):
    def test_rate_limit_and_dedup(self):
        from hclaw.infra.mq import Broker
        b = Broker(rate_limit_per_s=0.1)
        sub = b.subscribe("t", rate_limit=0.1)
        b.publish("t", {"a": 1}, mid="m1")
        b.publish("t", {"a": 1}, mid="m1")
        self.assertEqual(b.stats["deduped"], 1)
        for i in range(20):
            b.publish("t", {"i": i}, mid=f"m{i+2}")
        self.assertGreater(b.stats["dropped"], 0)
        b.unsubscribe(sub)


class TestSkillRegistry(unittest.TestCase):
    def test_parse_frontmatter(self):
        md = """---
name: 文件整理
description: 按规则重命名与归档下载目录
tier: core
tags: [文件, 归档]
permissions: [fs.read, fs.write]
---
# 步骤
1. 读目录
"""
        reg = SkillRegistry()
        from hclaw.core.registry import parse_skill_md
        s = parse_skill_md(md, None, "文件")
        self.assertEqual(s.name, "文件整理")
        self.assertEqual(s.tier, "core")
        self.assertEqual(s.tags, ["文件", "归档"])
        reg.add(s)
        self.assertEqual(reg.match("帮我把文件归档一下")[0].name, "文件整理")
        self.assertIn("文件整理", reg.prompt_index())


if __name__ == "__main__":
    unittest.main()
