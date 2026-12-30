"""2026-12-30 部署验证发现：/api/tts/queue/enqueue 要接 trace_id/source/device 透传。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from butler.api import tts_routes


class _Q:
    def __init__(self):
        self.kw = None

    def enqueue(self, text, **kw):
        self.kw = dict(kw)
        return type("R", (), {"accepted": True, "reason": "queued", "est_ms": 42})()

    def status(self):
        return {"size": 1}


class _Req:
    async def json(self):
        return {"text": "你好", "room": "ke_ting", "trace_id": "t-1",
                "source": "af", "device": "xiao_living", "engine": "xiaomi"}


class QueueRouteTraceTest(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue_route_passes_trace_source_device(self):
        q = _Q()
        with patch.object(tts_routes, "guard", lambda request: None), \
                patch("butler.tts.singleton.get_queue", lambda: q):
            resp = await tts_routes.queue_enqueue(_Req())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(q.kw.get("trace_id"), "t-1")
        self.assertEqual(q.kw.get("source"), "af")
        self.assertEqual(q.kw.get("device_ref"), "xiao_living")
        self.assertEqual(q.kw.get("engine"), "xiaomi")


if __name__ == "__main__":
    unittest.main()
