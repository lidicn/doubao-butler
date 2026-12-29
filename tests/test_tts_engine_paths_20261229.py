"""2026-12-29 语音队列 v2 第四批：两条引擎路径（默认 nowvoice / engine=xiaomi 小爱即时）。"""
from __future__ import annotations

import time
import unittest

from butler.tts.adapter import TTSManagerSpeaker
from butler.tts.queue import (
    ENGINE_NOWVOICE,
    ENGINE_XIAOMI,
    REASON_DROPPED_BAD_ENGINE,
    TTSItem,
    TTSQueue,
    TTSQueueConfig,
)


def _noon(ts):
    return time.struct_time((2026, 12, 29, 12, 0, 0, 2, 363, -1))


class EngineFieldTest(unittest.TestCase):
    def _q(self, **kw):
        return TTSQueue(speaker=None, config=TTSQueueConfig(**kw),
                        clock=lambda: 1_000_000.0, localtime=_noon)

    def test_default_engine_is_nowvoice(self):
        r = self._q().enqueue("你好")
        self.assertTrue(r.accepted)
        self.assertEqual(r.item.engine, ENGINE_NOWVOICE)

    def test_engine_xiaomi_is_normalized(self):
        r = self._q().enqueue("你好", engine="XIAOMI")
        self.assertTrue(r.accepted)
        self.assertEqual(r.item.engine, ENGINE_XIAOMI)

    def test_bad_engine_rejected(self):
        q = self._q()
        r = q.enqueue("你好", engine="edge")
        self.assertFalse(r.accepted)
        self.assertEqual(r.reason, REASON_DROPPED_BAD_ENGINE)
        self.assertEqual(q._dropped.get("bad_engine"), 1)

    def test_default_engine_is_a_param(self):
        q = self._q(default_engine=ENGINE_XIAOMI)
        self.assertEqual(q.enqueue("你好").item.engine, ENGINE_XIAOMI)


class _Dev:
    def __init__(self, did, room, ent, ha_entity):
        self.id = did
        self.type = "xiaomi"
        self.room = room
        self.area_id = "ke_ting"
        self.ha_entity = ha_entity
        self.ha_player_entity = ""
        self.ha_sensor = ""
        self.enabled = True

    def _canonical_room(self, r):
        return {"ke_ting": "客厅"}.get(r, r)


class _Reg:
    def __init__(self, devs):
        self._d = devs

    def all(self):
        return self._d

    def get(self, x):
        return next((d for d in self._d if d.id == x), None)

    def _canonical_room(self, r):
        return {"ke_ting": "客厅"}.get(r, r)


class _Ha:
    def __init__(self):
        self.calls = []

    async def notify_message(self, text, entity):
        self.calls.append((text, entity))
        return "ok"


class _Mgr:
    def __init__(self):
        self.ha = _Ha()

    async def synthesize(self, *a, **k):
        raise AssertionError("engine=xiaomi 不该走合成")


class XiaomiNativePathTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reg = _Reg([_Dev("xiao_living", "客厅", "notify.a", "notify.a"),
                    _Dev("xiao_living_right", "客厅", "notify.b", "notify.b")])
        self.m = _Mgr()
        self.sp = TTSManagerSpeaker(self.m, devices=reg)

    async def test_room_xiaomi_goes_native_all_entities(self):
        item = TTSItem(text="灯已打开", room="ke_ting", engine=ENGINE_XIAOMI)
        ok = await self.sp.speak(item)
        self.assertTrue(ok)
        self.assertEqual(self.m.ha.calls, [("灯已打开", "notify.a"), ("灯已打开", "notify.b")])
        self.assertEqual(self.m.ha.calls[0][0], "灯已打开")

    async def test_device_ref_xiaomi_goes_one_entity(self):
        item = TTSItem(text="书房好", device_ref="xiao_living", engine=ENGINE_XIAOMI)
        ok = await self.sp.speak(item)
        self.assertTrue(ok)
        self.assertEqual(self.m.ha.calls, [("书房好", "notify.a")])

    async def test_xiaomi_unresolved_returns_false(self):
        item = TTSItem(text="没人", room="nope", engine=ENGINE_XIAOMI)
        self.assertFalse(await self.sp.speak(item))
        self.assertEqual(self.m.ha.calls, [])


if __name__ == "__main__":
    unittest.main()
