"""数据与扩展层测试：人格 DSL、记忆、检查点、Lua 宿主 API、HTTP 鉴权。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from hclaw.ext.memory import QwenPawMemory
from hclaw.ext.lua_api import LuaHostAPI, LuaPermissionError
from hclaw.core.policy import Policy, PolicyViolation
from hclaw.infra.checkpoint import CheckpointStore
from hclaw.persona.dsl import Persona, load_builtin, parse


class TestPersonaDSL(unittest.TestCase):
    def test_nested_and_flow_lists(self):
        raw = parse(
            "id: alo\n"
            "name: 阿罗\n"
            "traits: [严谨, 简洁]\n"
            "permissions:\n  - \"fs.read:*\"\n  - ui.patch\n"
            "rules:\n  - 先给结论\n  - 不确定就说不确定\n"
            "limits:\n  max_subagents: 3\n"
        )
        self.assertEqual(raw["id"], "alo")
        self.assertEqual(raw["traits"], ["严谨", "简洁"])
        self.assertEqual(raw["permissions"], ["fs.read:*", "ui.patch"])
        self.assertEqual(raw["rules"][0], "先给结论")
        self.assertEqual(raw["limits"]["max_subagents"], 3)

    def test_multiline_block(self):
        raw = parse("desc: |\n  第一行\n  第二行\nnext: 1\n")
        self.assertIn("第一行\n第二行", raw["desc"])
        self.assertEqual(raw["next"], 1)

    def test_builtin_persona(self):
        p = load_builtin("alo")
        self.assertEqual(p.name, "阿罗")
        self.assertIn("agent.spawn", p.permissions)
        self.assertIn("简体中文", p.system_prompt)
        self.assertTrue(p.read_roots)

    def test_unknown_persona_falls_back(self):
        p = load_builtin("no-such-persona")
        self.assertEqual(p.id, "alo")


class TestPolicy(unittest.TestCase):
    def test_deny_wins(self):
        p = Policy(agent_id="a", allow=["fs.*"], deny=["fs.write:*"])
        p.check("fs.read:x")
        with self.assertRaises(PolicyViolation):
            p.check("fs.write:x")

    def test_unauthorized(self):
        p = Policy(agent_id="a", allow=["fs.read:*"])
        self.assertFalse(p.can("net.connect"))
        with self.assertRaises(PolicyViolation):
            p.check("net.connect")


class TestMemory(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.mem = QwenPawMemory(self.dir / "memory.jsonl")

    def test_remember_and_recall(self):
        self.mem.remember("hclaw 默认只绑定 127.0.0.1，出网需显式开启", namespace="ops", importance=0.9)
        self.mem.remember("阿罗的人格定义在 persona/builtin/alo.persona", namespace="dev")
        hits = self.mem.recall("本机安全模式 绑定地址", k=2)
        self.assertTrue(hits)
        self.assertIn("127.0.0.1", hits[0].text)

    def test_dedup_near_duplicate(self):
        a = self.mem.remember("记忆库使用 JSONL 追加写")
        b = self.mem.remember("记忆库使用 JSONL 追加写")
        self.assertEqual(a.id, b.id)
        self.assertEqual(len(self.mem.items), 1)

    def test_persist_reload(self):
        self.mem.remember("检查点支持一键回滚", namespace="ops")
        reopened = QwenPawMemory(self.dir / "memory.jsonl")
        self.assertEqual(len(reopened.items), 1)

    def test_decay_and_purge(self):
        self.mem.remember("临时上下文", importance=0.05)
        self.assertGreaterEqual(self.mem.decay(floor=0.5), 1)
        self.mem.remember("另一条", namespace="tmp")
        self.assertEqual(self.mem.purge("tmp"), 1)


class TestCheckpoint(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.data = self.root / "data"
        self.data.mkdir()
        (self.data / "memory.jsonl").write_text('{"a":1}\n', encoding="utf-8")
        (self.data / "ui").mkdir()
        (self.data / "ui" / "panel.html").write_text("<b>hi</b>", encoding="utf-8")
        self.store = CheckpointStore(self.root / "snaps", sources={
            "memory.jsonl": self.data / "memory.jsonl",
            "ui": self.data / "ui",
        })

    def test_snapshot_verify_restore(self):
        snap = self.store.snapshot(tag="s1", state={"turn": 3})
        self.assertTrue((snap.path / "manifest.json").exists())
        self.assertTrue(self.store.verify("s1"))

        (self.data / "memory.jsonl").write_text('{"a":2}\n', encoding="utf-8")
        self.store.restore("s1")
        self.assertEqual((self.data / "memory.jsonl").read_text(encoding="utf-8"), '{"a":1}\n')

    def test_tamper_detected(self):
        self.store.snapshot(tag="s2")
        (self.store.root / "s2" / "payload" / "memory.jsonl").write_text("x", encoding="utf-8")
        self.assertFalse(self.store.verify("s2"))
        with self.assertRaises(ValueError):
            self.store.restore("s2")

    def test_migrate_zip(self):
        self.store.snapshot(tag="s3")
        z = self.store.migrate("s3")
        self.assertTrue(z.exists())
        import zipfile
        with zipfile.ZipFile(z) as zf:
            self.assertIn("manifest.json", zf.namelist())


class TestLuaHostAPI(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.api = LuaHostAPI(workspace=self.ws, policy=Policy(agent_id="lua", allow=["fs.read:*", "fs.write:*"]))

    def test_fs_sandbox(self):
        self.api.fs_write("notes/a.txt", "hello")
        self.assertEqual(self.api.fs_read("notes/a.txt"), "hello")
        with self.assertRaises(LuaPermissionError):
            self.api.fs_read("../../etc/passwd")

    def test_tool_call_missing(self):
        r = self.api.tool_call("nogood", {})
        self.assertFalse(r["ok"])

    def test_json_roundtrip(self):
        self.assertEqual(self.api.json_decode(self.api.json_encode({"a": "中文"})), {"a": "中文"})


class TestHTTPAuth(unittest.TestCase):
    def test_token_required(self):
        from hclaw.ui.server import ConsoleServer
        from hclaw.core.orchestrator import Orchestrator
        from hclaw.config import Config
        import urllib.request
        import urllib.error

        cfg = Config()
        cfg.network.host = "127.0.0.1"
        cfg.network.port = 0
        cfg.network.token = "t0ken"
        cfg.network.validate()
        srv = ConsoleServer(Orchestrator(config=cfg), cfg)
        url = srv.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + "/api/state", timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            req = urllib.request.Request(url + "/api/state",
                                         headers={"X-HCLaw-Token": "t0ken"})
            data = json.loads(urllib.request.urlopen(req, timeout=5).read())
            self.assertEqual(data["runtime"], "local")
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
