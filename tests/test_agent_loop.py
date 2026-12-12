"""Agent 循环与工具协议的单测：解析、真派生子 Agent、步数上限、显式 /spawn。"""

import asyncio
import tempfile
import unittest
from pathlib import Path

from hclaw.config import Config
from hclaw.core.orchestrator import Orchestrator, _parse_action, _salvage_answer
from hclaw.core.runtime_adapter import Reply
from hclaw.protocol.messages import Envelope, Kind, Message, Role


class ScriptedRuntime:
    """按剧本回话：每次 complete 吐一句，think 给子 Agent 一个固定结果。"""

    name = "scripted"
    loop_capable = True
    system_prompt = "你是测试用助手。"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def complete(self, messages):
        self.calls += 1
        return self.script.pop(0) if self.script else '{"tool":"final","args":{"answer":"没词了"}}'

    async def think(self, env):
        return Reply(content="子 Agent 结果：三条要点", data={"role": env.message.data.get("role")})

    async def cancel(self, session_id):
        return None


def make_orch(runtime, **quota):
    cfg = Config()
    cfg.data_dir = Path(tempfile.mkdtemp())
    cfg.ensure_dirs()
    for k, v in quota.items():
        setattr(cfg.quota, k, v)
    return Orchestrator(config=cfg, runtime=runtime)


def run_turn(orch, text):
    sid = orch.create_session().id
    env = Envelope(session_id=sid, message=Message(role=Role.USER, kind=Kind.TEXT, content=text))
    return asyncio.run(orch.dispatch(env))


class ParseTest(unittest.TestCase):
    def test_plain_text_is_final(self):
        a = _parse_action("就直接回答，没有 JSON。")
        self.assertEqual(a["tool"], "final")
        self.assertIn("直接回答", a["args"]["answer"])

    def test_spawn(self):
        a = _parse_action('{"thought":"拆","tool":"spawn","args":{"role":"审查者","task":"挑坑"}}')
        self.assertEqual(a["tool"], "spawn")
        self.assertEqual(a["args"]["role"], "审查者")

    def test_broken_json_salvage(self):
        raw = '{"thought":"x","tool":"final","args":{"answer":"第一行\n第二行"}}'
        a = _parse_action(raw)
        self.assertEqual(a["tool"], "final")
        self.assertEqual(a["args"]["answer"], "第一行\n第二行")
        self.assertEqual(_salvage_answer(raw), "第一行\n第二行")

    def test_fenced_json(self):
        a = _parse_action('```json\n{"tool":"final","args":{"answer":"好"}}\n```')
        self.assertEqual(a["args"]["answer"], "好")


class LoopTest(unittest.TestCase):
    def test_loop_spawns_and_summarizes(self):
        rt = ScriptedRuntime([
            '{"thought":"让审查者挑坑","tool":"spawn","args":{"role":"审查者","task":"挑三个坑"}}',
            '{"thought":"汇总","tool":"final","args":{"answer":"汇总：三条要点。"}}',
        ])
        orch = make_orch(rt)
        res = run_turn(orch, "帮我查并挑坑")
        self.assertIsNone(res.blocked)
        self.assertTrue(res.spawned, "应当真的派生了一个子 Agent")
        phases = [s["phase"] for s in res.steps]
        self.assertIn("tool", phases)
        self.assertIn("observe", phases)
        self.assertEqual(res.steps[-1]["phase"], "final")
        self.assertIn("汇总", res.text())

        child = orch.sessions[res.spawned[0]]
        self.assertEqual(child.meta.get("status"), "done")
        self.assertIn("三条要点", child.meta.get("result", ""))

        dirs = [r["dir"] for r in orch.sessions[res.session_id].history]
        self.assertIn("trace", dirs)
        self.assertIn("child", dirs)

    def test_quota_rejects_and_model_recovers(self):
        rt = ScriptedRuntime([
            '{"tool":"spawn","args":{"role":"h","task":"子任务"}}',
            '{"tool":"final","args":{"answer":"不派了，直接答。"}}',
        ])
        orch = make_orch(rt, max_subagents_per_session=0)
        res = run_turn(orch, "派个活")
        self.assertFalse(res.spawned)
        self.assertTrue(any(s["phase"] == "error" for s in res.steps))
        self.assertIn("直接答", res.text())

    def test_step_budget_is_enforced(self):
        rt = ScriptedRuntime(['{"tool":"memory_write","args":{"text":"记一条"}}'] * 5)
        orch = make_orch(rt, max_agent_steps=2)
        res = run_turn(orch, "写点东西")
        self.assertLessEqual(len(res.steps), 3)
        self.assertTrue(res.text(), "步数用尽也必须给出可读回复")

    def test_explicit_spawn_command(self):
        rt = ScriptedRuntime(['{"tool":"final","args":{"answer":"收到子结果。"}}'])
        orch = make_orch(rt)
        res = run_turn(orch, "/spawn 审查者 | 说三条")
        self.assertTrue(res.spawned)
        self.assertIn("收到子结果", res.text())


if __name__ == "__main__":
    unittest.main()
