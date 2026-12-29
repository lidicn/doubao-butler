"""2026-12-29 语音队列 v2 第一批：字数/估时硬闸 + est_ms 回执 + room 扇出多台。

用户拍板（12-29）：
- 字数/估时阈值「不能确定的都设置成参数，在测试中逐步确定调优」→ TTSQueueConfig 的
  `text_max_chars` / `text_max_est_ms`。
- 「按区域播报」：room → 该 area 的**所有**可播 xiaomi（现在只回第一台）。
- 全量日志：丢弃必须点名（`TTS_DROPPED reason=...`）。
"""
from __future__ import annotations

import asyncio
import unittest

from butler.tts import adapter as adapter_mod
from butler.tts.adapter import TTSManagerSpeaker
from butler.tts.queue import (
    REASON_DROPPED_TEXT_TOO_LONG,
    TTSItem,
    TTSQueue,
    TTSQueueConfig,
)


class _Sp:
    """speaker 桩（TTSQueue 只用到 .speak）。"""

    def __init__(self):
        self.items = []

    async def speak(self, item):
        self.items.append(item)
        return True


class GateTest(unittest.TestCase):
    def _q(self, **kw):
        return TTSQueue(speaker=_Sp(), config=TTSQueueConfig(**kw), clock=lambda: 1_000_000.0)

    def test_est_ms_returned(self):
        q = self._q()
        r = q.enqueue("你好", priority=3)
        self.assertTrue(r.accepted)
        self.assertEqual(r.est_ms, 2 * 200 + 2000)
        self.assertEqual(r.est_ms, r.item.duration_ms)

    def test_text_max_chars_is_param_and_rejects(self):
        q = self._q(text_max_chars=10)
        r = q.enqueue("这" * 11, priority=3)
        self.assertFalse(r.accepted)
        self.assertEqual(r.reason, REASON_DROPPED_TEXT_TOO_LONG)
        self.assertEqual(q._dropped.get("text_too_long"), 1)
        # 参数可调：放宽后同一条可收
        q2 = self._q(text_max_chars=20)
        self.assertTrue(q2.enqueue("这" * 11, priority=3).accepted)

    def test_text_max_est_ms_gate(self):
        # 10 字 = 10*200+2000 = 4000ms；阈值 3000 → 拒
        q = self._q(text_max_est_ms=3000)
        self.assertFalse(q.enqueue("十" * 10).accepted)
        q2 = self._q(text_max_est_ms=5000)
        self.assertTrue(q2.enqueue("十" * 10).accepted)

    def test_zero_means_off(self):
        q = self._q(text_max_chars=0, text_max_est_ms=0)
        self.assertTrue(q.enqueue("这" * 500).accepted)

    def test_drop_is_logged_with_reason(self):
        q = self._q(text_max_chars=5)
        with self.assertLogs("butler.tts.queue", level="WARNING") as cap:
            q.enqueue("这" * 6, priority=2, trace_id="tr1")
        joined = "\n".join(cap.output)
        self.assertIn("TTS_DROPPED", joined)
        self.assertIn(REASON_DROPPED_TEXT_TOO_LONG, joined)
        self.assertIn("trace=tr1", joined)


class _Dev:
    def __init__(self, did, room, area, ent, enabled=True):
        self.id = did
        self.type = "xiaomi"
        self.room = room
        self.area_id = area
        self.ha_player_entity = ent
        self.enabled = enabled

    def _canonical_room(self, r):
        return {"ke_ting": "客厅", "shu_fang": "书房"}.get(r, r)


class _Reg:
    def __init__(self, devs):
        self._d = devs

    def all(self):
        return self._d

    def _canonical_room(self, r):
        return {"ke_ting": "客厅", "shu_fang": "书房"}.get(r, r)


class _HA:
    async def get_xiaoai_id(self, ent):
        return {"media_player.a": "uid-a", "media_player.b": "uid-b",
                "media_player.c": "uid-c"}.get(ent)


class _Queue:
    def __init__(self):
        self.enqueued = []

    async def enqueue(self, uid, res, trace_id=""):
        self.enqueued.append((uid, res, trace_id))
        return True


class _Manager:
    def __init__(self):
        self.ha = _HA()
        self.queue = _Queue()
        self.synth_calls = 0
        self.spoken = []

    async def synthesize(self, text, **kw):
        self.synth_calls += 1
        return kind("TTSSynth")

    async def speak(self, text, **kw):
        self.spoken.append((text, kw))
        return None


def kind(provider="nowvoice"):
    return type("R", (), {"provider": provider, "public_url": "http://x/y.mp3", "voice": "v"})()


class RoomFanoutTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reg = _Reg([
            _Dev("xiao_living", "客厅", "ke_ting", "media_player.a"),
            _Dev("xiao_living_right", "客厅", "ke_ting", "media_player.b"),
            _Dev("xiao_study", "书房", "shu_fang", "media_player.c"),
        ])
        self.mgr = _Manager()
        self.sp = TTSManagerSpeaker(self.mgr, devices=self.reg)

    def test_player_entities_returns_all_in_room(self):
        self.assertEqual(self.sp._player_entities("ke_ting"), ["media_player.a", "media_player.b"])
        self.assertEqual(self.sp._player_entities("客厅"), ["media_player.a", "media_player.b"])
        self.assertEqual(self.sp._player_entities("shu_fang"), ["media_player.c"])
        self.assertEqual(self.sp._player_entity("ke_ting"), "media_player.a")  # 旧接口仍首台

    async def test_room_fanout_synthesizes_once_enqueues_all(self):
        item = TTSItem(text="客厅播报", room="ke_ting", trace_id="t-room")
        ok = await self.sp.speak(item)
        self.assertTrue(ok)
        self.assertEqual(self.mgr.synth_calls, 1, "扇出多台只能合成一次")
        self.assertEqual([u for u, _, _ in self.mgr.queue.enqueued], ["uid-a", "uid-b"])
        self.assertTrue(all(r is self.mgr.queue.enqueued[0][1] for _, r, _ in self.mgr.queue.enqueued),
                        "多台共用同一份 TTSResult/URL")
        self.assertEqual(self.mgr.queue.enqueued[0][2], "t-room")
        self.assertEqual(self.mgr.spoken, [], "multi-device fanout 不该走 manager.speak（会逐台合成）")

    async def test_single_device_room_keeps_old_path(self):
        item = TTSItem(text="书房播报", room="shu_fang", trace_id="t-s")
        ok = await self.sp.speak(item)
        self.assertTrue(ok)
        self.assertEqual(len(self.mgr.spoken), 1, "单台仍走原 manager.speak 路")


if __name__ == "__main__":
    unittest.main()
