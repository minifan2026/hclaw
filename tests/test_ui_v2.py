"""v0.2 新增能力测试：记忆后端切换、子 Agent 真实执行、设置接口。

这一组覆盖的是"产品承诺"而不是内部实现：
- 记忆能在三种后端之间切换，切换后旧条目仍然召回
- 子 Agent 派出后真的跑出结果，并回到父 Agent 名下
- 设置接口改完即生效（含后端回落提示）
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from hclaw.config import Config
from hclaw.core.orchestrator import Orchestrator
from hclaw.ext.memory_backends import MemoryService
from hclaw.ui.server import ConsoleServer


class TestMemoryBackends(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "memory.jsonl"
        self.mem = MemoryService("qwenpaw", self.path)

    def test_semantic_recall(self):
        self.mem.remember("hclaw 默认端口是 8787", importance=0.9)
        self.mem.remember("打包之后要用 minifan 证书签名", importance=0.7)
        hits = self.mem.recall("端口是多少", k=3)
        self.assertTrue(hits)
        self.assertIn("8787", hits[0].text)

    def test_switch_keeps_data(self):
        self.mem.remember("用户偏好中文回复，结论先行", importance=0.8)
        self.mem.switch("simple")
        self.assertEqual(self.mem.stats()["backend"], "simple")
        self.assertTrue(self.mem.recall("中文回复", k=2))

    def test_off_backend(self):
        self.mem.switch("off")
        self.assertEqual(self.mem.recall("任意查询"), [])
        self.assertEqual(self.mem.items_page(), [])
        with self.assertRaises(RuntimeError):
            self.mem.remember("写不进去")

    def test_unknown_backend_rejected(self):
        with self.assertRaises(ValueError):
            self.mem.switch("redis")


class TestSpawnAgent(unittest.TestCase):
    def setUp(self):
        self.orch = Orchestrator(config=Config())

    def test_child_runs_and_reports(self):
        parent = self.orch.create_session("alo")

        async def scenario():
            child_id = await self.orch.spawn_agent(parent.id, "用一句话说明你负责什么", "helper")
            for _ in range(40):
                child = self.orch.sessions.get(child_id)
                if child and child.meta.get("status") != "running":
                    break
                await asyncio.sleep(0.05)
            return child_id

        child_id = asyncio.run(scenario())
        child = self.orch.sessions[child_id]
        self.assertEqual(child.meta["status"], "done")
        self.assertTrue(child.meta.get("result"))
        payload = self.orch.agents_payload()
        rows = {r["id"]: r for r in payload["agents"]}
        self.assertIn(child_id, rows)
        self.assertEqual(rows[child_id]["parent"], parent.id)
        # 结果同时回写到父会话
        self.assertTrue(any(r.get("dir") == "child" for r in parent.history))

    def test_quota_enforced(self):
        self.orch.quota.max_subagents_per_session = 1
        parent = self.orch.create_session("alo")

        async def scenario():
            await self.orch.spawn_agent(parent.id, "任务一", "helper")
            with self.assertRaises(Exception):
                await self.orch.spawn_agent(parent.id, "任务二", "helper")

        asyncio.run(scenario())

    def test_empty_task_rejected(self):
        parent = self.orch.create_session("alo")
        with self.assertRaises(Exception):
            asyncio.run(self.orch.spawn_agent(parent.id, "   ", "helper"))


class FakeApp:
    """只实现设置页需要的最小接口，用于打 HTTP 层。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.notes = []

    def settings_payload(self):
        return {"version": "0.2.0", "theme": self.cfg.theme,
                "memory_backend": self.cfg.memory_backend, "runtime": "local",
                "runtime_actual": "local", "llm_model": self.cfg.llm_model,
                "llm_base_url": self.cfg.llm_base_url,
                "llm_temperature": self.cfg.llm_temperature,
                "quota": {"max_subagents_per_session": 4, "max_depth": 3},
                "network": {"host": "127.0.0.1", "port": 0, "token": "dev-token", "allow_lan": False},
                "paths": {"data": "tmp"}}

    def apply_settings(self, patch):
        for k in ("theme", "memory_backend", "llm_model"):
            if k in patch:
                setattr(self.cfg, k, patch[k])
        return {"ok": True, "applied": patch, "notes": [], "settings": self.settings_payload()}

    def models(self):
        return {"ok": True, "reachable": False, "models": [], "current": "x", "base_url": "x"}


class TestSettingsApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config()
        cls.cfg.network.host = "127.0.0.1"
        cls.cfg.network.port = 0
        cls.cfg.network.token = "dev-token"
        cls.cfg.network.validate()
        cls.app = FakeApp(cls.cfg)
        cls.mem = MemoryService("qwenpaw", Path(tempfile.mkdtemp()) / "memory.jsonl")
        cls.srv = ConsoleServer(Orchestrator(config=cls.cfg), cls.cfg, app=cls.app, memory=cls.mem)
        cls.url = cls.srv.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def _post(self, path, payload):
        req = urllib.request.Request(
            self.url + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "X-HCLaw-Token": "dev-token"},
            method="POST")
        return json.loads(urllib.request.urlopen(req, timeout=30).read())

    def _get(self, path):
        req = urllib.request.Request(self.url + path, headers={"X-HCLaw-Token": "dev-token"})
        return json.loads(urllib.request.urlopen(req, timeout=30).read())

    def test_settings_roundtrip(self):
        s = self._get("/api/settings")
        self.assertTrue(s["ok"])
        self.assertIn("theme", s)
        r = self._post("/api/settings", {"theme": "light", "memory_backend": "simple"})
        self.assertEqual(r["settings"]["theme"], "light")
        self.assertEqual(r["settings"]["memory_backend"], "simple")

    def test_agents_endpoint(self):
        a = self._get("/api/agents")
        self.assertTrue(a["ok"])
        self.assertIn("quota", a)

    def test_memory_endpoints(self):
        add = self._post("/api/memory", {"text": "接口测试写入", "importance": 0.4})
        self.assertTrue(add["ok"])
        lst = self._get("/api/memory/list")
        self.assertTrue(any(i["text"] == "接口测试写入" for i in lst["items"]))
        del_ = self._post("/api/memory/delete", {"id": add["item"]["id"]})
        self.assertTrue(del_["ok"])


if __name__ == "__main__":
    unittest.main()
