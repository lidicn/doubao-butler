"""2026-12-29 语音队列 v2 第二批：房间锁（同 area 同刻只一条，跨 area 并行）。

用户拍板：room 扇出多台 + 房间锁 本轮完成；「不确定的阈值一律做成参数」。
锁的判据：同 room / 同 device 的 key 在 `_busy_keys` 里互斥；别的房间照跑；
持锁到 speaker.wait_playback_done（PlaybackQueue.wait_idle）真播完才放。
"""
from __future__ import annotations

import asyncio
import time
import unittest

from butler.tts.adapter import TTSManagerSpeaker
from butler.tts.queue import TTSItem, TTSQueue, TTSQueueConfig


def _noon(ts):
    return time.struct_time((2026, 12, 29, 12, 0, 0, 2, 363, -1))


class _Speaker:
    def __init__(self, speak_s=0.005, wait_s=0.0):
        self.active = 0
        self.max_active = 0
        self.events = []
        self.speak_s = speak_s
        self.wait_s = wait_s

    async def speak(self, item):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.events.append(("speak_start", item.text))
        await asyncio.sleep(self.speak_s)
        self.events.append(("speak_end", item.text))
        self.active -= 1
        return True

    async def wait_playback_done(self, item):
        self.events.append(("wait_start", item.text))
        if self.wait_s:
            await asyncio.sleep(self.wait_s)
        self.events.append(("wait_end", item.text))


class LockKeysTest(unittest.TestCase):
    def test_lock_keys_by_target(self):
        q = TTSQueue(speaker=None)
        self.assertEqual(q._lock_keys(TTSItem(text="x", room="ke_ting")), ("room:ke_ting",))
        self.assertEqual(q._lock_keys(TTSItem(text="x", device_id="uid-a")), ("device:uid-a",))
        self.assertEqual(q._lock_keys(TTSItem(text="x", device_ref="xiao_living")),
                         ("device_ref:xiao_living",))
        self.assertEqual(q._lock_keys(TTSItem(text="x")), ("*",))

    def test_blocked_by_lock(self):
        q = TTSQueue(speaker=None)
        q._busy_keys.add("room:ke_ting")
        self.assertTrue(q._blocked_by_lock(TTSItem(text="x", room="ke_ting")))
        self.assertFalse(q._blocked_by_lock(TTSItem(text="x", room="shu_fang")))
        self.assertTrue(q._blocked_by_lock(TTSItem(text="x")))  # * 与任何已占锁冲突

    def test_room_lock_is_a_param(self):
        self.assertTrue(TTSQueueConfig().room_lock_enabled)
        q = TTSQueue(speaker=None, config=TTSQueueConfig(room_lock_enabled=False))
        self.assertEqual(q._lock_keys(TTSItem(text="x", room="ke_ting")), ())


class RoomLockRunTest(unittest.IsolatedAsyncioTestCase):
    async def _wait_events(self, sp, n, timeout=3.0):
        end = asyncio.get_running_loop().time() + timeout
        while len(sp.events) < n:
            if asyncio.get_running_loop().time() > end:
                self.fail(f"timeout waiting events {n}, got {sp.events}")
            await asyncio.sleep(0.005)

    async def test_same_room_is_serial_and_waits_for_playback_done(self):
        sp = _Speaker(speak_s=0.01, wait_s=0.03)
        q = TTSQueue(speaker=sp, config=TTSQueueConfig(),
                     clock=lambda: 1_000_000.0, localtime=_noon)
        q.enqueue("A1", priority=3, room="ke_ting")
        q.enqueue("A2", priority=3, room="ke_ting")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_events(sp, 8)
        await q.stop()
        self.assertEqual(sp.max_active, 1, "同房间不该并行")
        ev = sp.events
        self.assertLess(ev.index(("wait_end", "A1")), ev.index(("speak_start", "A2")),
                        "第二条必须等第一条真播完（wait_playback_done 回来）才起")

    async def test_different_rooms_run_in_parallel(self):
        sp = _Speaker(speak_s=0.05, wait_s=0.01)
        q = TTSQueue(speaker=sp, config=TTSQueueConfig(),
                     clock=lambda: 1_000_000.0, localtime=_noon)
        q.enqueue("A", priority=3, room="ke_ting")
        q.enqueue("B", priority=3, room="shu_fang")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_events(sp, 8)
        await q.stop()
        self.assertGreaterEqual(sp.max_active, 2, "不同房间应能同时跑")

    async def test_same_device_is_serial(self):
        sp = _Speaker(speak_s=0.03)
        q = TTSQueue(speaker=sp, config=TTSQueueConfig(),
                     clock=lambda: 1_000_000.0, localtime=_noon)
        q.enqueue("D1", priority=3, device_id="uid-a", dedupe_key="d1")
        q.enqueue("D2", priority=3, device_id="uid-a", dedupe_key="d2")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_events(sp, 8)
        await q.stop()
        self.assertEqual(sp.max_active, 1, "同 device 必须串行")

    async def test_lock_switch_off_lets_same_room_parallel(self):
        sp = _Speaker(speak_s=0.05)
        q = TTSQueue(speaker=sp, config=TTSQueueConfig(room_lock_enabled=False),
                     clock=lambda: 1_000_000.0, localtime=_noon)
        q.enqueue("A1", priority=3, room="ke_ting")
        q.enqueue("A2", priority=3, room="ke_ting")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_events(sp, 4)
        await q.stop()
        self.assertGreaterEqual(sp.max_active, 2)


class _Dev:
    def __init__(self, did, room, area, ent):
        self.id = did
        self.type = "xiaomi"
        self.room = room
        self.area_id = area
        self.ha_player_entity = ent
        self.enabled = True

    def _canonical_room(self, r):
        return {"ke_ting": "客厅"}.get(r, r)


class _Reg:
    def __init__(self, devs):
        self._d = devs

    def all(self):
        return self._d

    def _canonical_room(self, r):
        return {"ke_ting": "客厅"}.get(r, r)


class _HA:
    async def get_xiaoai_id(self, ent):
        return {"media_player.a": "uid-a", "media_player.b": "uid-b"}.get(ent)


class _Q:
    def __init__(self):
        self.enqueued = []
        self.idle_calls = []

    async def enqueue(self, uid, res, trace_id=""):
        self.enqueued.append(uid)
        return True

    async def wait_idle(self, uid, *, timeout=None):
        self.idle_calls.append((uid, timeout))
        return True


class _M:
    def __init__(self):
        self.ha = _HA()
        self.queue = _Q()
        self.synth = 0

    async def synthesize(self, text, **kw):
        self.synth += 1
        return type("R", (), {"provider": "nowvoice", "public_url": "http://x/y.mp3",
                              "voice": "v"})()

    async def speak(self, text, **kw):
        return None


class AdapterWaitPlaybackDoneTest(unittest.IsolatedAsyncioTestCase):
    async def test_room_fanout_records_all_uids_and_waits_all(self):
        reg = _Reg([_Dev("xiao_living", "客厅", "ke_ting", "media_player.a"),
                    _Dev("xiao_living_right", "客厅", "ke_ting", "media_player.b")])
        m = _M()
        sp = TTSManagerSpeaker(m, devices=reg)
        item = TTSItem(text="客厅播报", room="ke_ting")
        self.assertTrue(await sp.speak(item))
        self.assertEqual(item._resolved_device_ids, ["uid-a", "uid-b"])
        await sp.wait_playback_done(item)
        self.assertEqual([u for u, _ in m.queue.idle_calls], ["uid-a", "uid-b"])

    async def test_no_wait_idle_degrades_silently(self):
        class _Q2:
            async def enqueue(self, uid, res, trace_id=""):
                return True

        class _M2:
            def __init__(self):
                self.ha = _HA()
                self.queue = _Q2()

        sp = TTSManagerSpeaker(_M2(), devices=_Reg([_Dev("xiao_living", "客厅", "ke_ting", "media_player.a")]))
        item = TTSItem(text="x", room="ke_ting")
        await sp.wait_playback_done(item)   # 不抛


if __name__ == "__main__":
    unittest.main()
