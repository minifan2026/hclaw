"""控制台接口联调测试：建会话 → 对话 → 暂停/恢复 → 终止 → 快照。"""

from __future__ import annotations

import json
import unittest
import urllib.request
from pathlib import Path
import tempfile

from hclaw.config import Config
from hclaw.core.orchestrator import Orchestrator
from hclaw.infra.checkpoint import CheckpointStore
from hclaw.ui.server import ConsoleServer


class TestConsoleFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = Config()
        cls.cfg.network.host = "127.0.0.1"
        cls.cfg.network.port = 0
        cls.cfg.network.token = "dev-token"
        cls.cfg.network.validate()
        tmp = Path(tempfile.mkdtemp())
        cls.store = CheckpointStore(tmp / "snaps")
        cls.srv = ConsoleServer(Orchestrator(config=cls.cfg), cls.cfg, checkpoint=cls.store)
        cls.url = cls.srv.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "X-HCLaw-Token": "dev-token"},
            method="POST",
        )
        return json.loads(urllib.request.urlopen(req, timeout=30).read())

    def _get(self, path: str) -> dict:
        req = urllib.request.Request(self.url + path, headers={"X-HCLaw-Token": "dev-token"})
        return json.loads(urllib.request.urlopen(req, timeout=30).read())

    def test_full_flow(self):
        s = self._post("/api/session", {})
        self.assertTrue(s["ok"])
        sid = s["session"]["id"]

        c = self._post("/api/chat", {"session": sid, "text": "ping"})
        self.assertTrue(c["ok"])
        self.assertEqual(c["text"], "pong")

        p = self._post("/api/session/action", {"session": sid, "action": "pause"})
        self.assertEqual(p["session"]["state"], "paused")
        r = self._post("/api/session/action", {"session": sid, "action": "resume"})
        self.assertEqual(r["session"]["state"], "running")

        t = self._post("/api/session/action", {"session": sid, "action": "terminate"})
        self.assertTrue(t["ok"])

        snap = self._post("/api/snapshot", {})
        self.assertTrue(snap["ok"])
        self.assertTrue(self.store.verify(snap["snapshot"]["tag"]))

        state = self._get("/api/state")
        self.assertEqual(state["runtime"], "local")
        self.assertIn("ui", state)

    def test_ui_patch_is_ephemeral(self):
        r = self._post("/api/ui/patch", {"html": "<b>自定义面板</b>"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["ephemeral"])
        state = self._get("/api/state")
        self.assertIn("自定义面板", state["ui"]["ephemeral"]["html"])
        self._post("/api/ui/reset", {})
        self.assertEqual(self._get("/api/state")["ui"]["ephemeral"]["html"], "")

    def test_unauthorized_blocked(self):
        import urllib.error
        req = urllib.request.Request(self.url + "/api/state")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("未鉴权请求不应成功")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 401)


if __name__ == "__main__":
    unittest.main()
