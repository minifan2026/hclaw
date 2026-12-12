"""Ollama 后端测试：用本地桩服务模拟 /api/tags 与 /api/chat，不依赖真模型。"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hclaw.core.runtime_adapter import OllamaRuntime
from hclaw.protocol.messages import Envelope, Message, Role


class StubOllama(BaseHTTPRequestHandler):
    received: list = []

    def log_message(self, *args):  # 静音
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            self._json({"models": [{"name": "qwen2.5:7b-instruct"}, {"name": "llama3:latest"}]})
        else:
            self.send_error(404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(n).decode())
        StubOllama.received.append(payload)
        if payload.get("model") == "missing:model":
            self.send_error(404, "model not found")
            return
        self._json({
            "model": payload["model"],
            "message": {"role": "assistant", "content": "收到：" + payload["messages"][-1]["content"]},
            "eval_count": 12,
            "total_duration": 1_500_000,
            "done": True,
        })


class TestOllamaRuntime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), StubOllama)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _rt(self, model="qwen2.5:7b-instruct"):
        return OllamaRuntime(model=model, base_url=f"http://127.0.0.1:{self.port}")

    def test_available_and_models(self):
        rt = self._rt()
        self.assertTrue(rt.available())
        self.assertIn("llama3:latest", rt.models())
        self.assertTrue(rt.has_model())
        self.assertFalse(self._rt("missing:model").has_model())

    def test_think_passes_persona_and_history(self):
        StubOllama.received.clear()
        rt = self._rt()
        env = Envelope(session_id="s1", message=Message(role=Role.USER, content="第一问"))
        r1 = asyncio.run(rt.think(env))
        self.assertIn("第一问", r1.content)
        self.assertEqual(r1.data["eval_count"], 12)

        env2 = Envelope(session_id="s1", message=Message(role=Role.USER, content="第二问"))
        asyncio.run(rt.think(env2))
        payload = StubOllama.received[-1]
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user", "assistant", "user"])
        self.assertFalse(payload["stream"])

    def test_bad_model_raises_runtime_error(self):
        rt = self._rt("missing:model")
        with self.assertRaises(RuntimeError):
            asyncio.run(rt.think(Envelope(session_id="s2", message=Message(role=Role.USER, content="x"))))

    def test_unreachable(self):
        rt = OllamaRuntime(base_url="http://127.0.0.1:1")
        self.assertFalse(rt.available())
        with self.assertRaises(RuntimeError):
            asyncio.run(rt.think(Envelope(session_id="s3", message=Message(role=Role.USER, content="x"))))

    def test_cancel_short_circuits(self):
        rt = self._rt()
        asyncio.run(rt.cancel("s4"))
        r = asyncio.run(rt.think(Envelope(session_id="s4", message=Message(role=Role.USER, content="x"))))
        self.assertIn("终止协议", r.content)


if __name__ == "__main__":
    unittest.main()
