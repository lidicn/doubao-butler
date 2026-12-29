"""2026-12-29 语音队列 v2 第三批：P1 插队 + 打断（只打与它锁冲突的低档在播）。"""
from __future__ import annotations

import asyncio
import time
import unittest

from butler.tts.queue import PRIORITY_ALERT, TTSItem, TTSQueue, TTSQueueConfig


def _noon(ts):
    return time.struct_time((2026, 12, 29, 12, 0, 0, 2, 363, -1))


class _GateSpeaker:
    def __init__(self):
        self.events = []
        self.preempt_calls = []
        self.gates = {}

    def gate(self, text):
        return self.gates.setdefault(text, asyncio.Event())

    async def speak(self, item):
        self.events.append(("speak", item.text))
        item._resolved_device_ids = ["uid-" + item.text]
        return True

    async def wait_playback_done(self, item):
        self.events.append(("wait_start", item.text))
        await self.gate(item.text).wait()
        self.events.append(("wait_end", item.text))

    async def preempt(self, item):
        self.preempt_calls.append(item.text)
        self.events.append(("preempt", item.text))
        self.gate(item.text).set()


class PreemptTest(unittest.IsolatedAsyncioTestCase):
    async def _wait_for(self, cond, timeout=3.0):
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() > end:
                self.fail("timeout")
            await asyncio.sleep(0.005)

    def _q(self, sp):
        return TTSQueue(speaker=sp, config=TTSQueueConfig(),
                        clock=lambda: 1_000_000.0, localtime=_noon)

    async def test_p1_preempts_same_room_low_and_marks_interrupted(self):
        sp = _GateSpeaker()
        q = self._q(sp)
        q.enqueue("LOW", priority=3, room="ke_ting")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_for(lambda: ("wait_start", "LOW") in sp.events)

        with self.assertLogs("butler.tts.queue", level="WARNING") as cap:
            q.enqueue("P1", priority=PRIORITY_ALERT, room="ke_ting")
        joined = "\n".join(cap.output)
        self.assertIn("TTS_PREEMPT", joined)
        self.assertIn("TTS_INTERRUPTED", joined)

        await self._wait_for(lambda: ("wait_end", "LOW") in sp.events)
        sp.gate("P1").set()
        await self._wait_for(lambda: ("wait_end", "P1") in sp.events)
        await q.stop()

        self.assertEqual(sp.preempt_calls, ["LOW"])
        self.assertEqual(q.status()["dropped"]["interrupted"], 1)
        ev = sp.events
        self.assertLess(ev.index(("preempt", "LOW")), ev.index(("speak", "P1")),
                        "P1 必须等被打断的 LOW 让锁后才上")

    async def test_p1_does_not_preempt_other_room(self):
        sp = _GateSpeaker()
        q = self._q(sp)
        q.enqueue("LOW", priority=3, room="ke_ting")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_for(lambda: ("wait_start", "LOW") in sp.events)
        q.enqueue("P1", priority=PRIORITY_ALERT, room="shu_fang")
        await self._wait_for(lambda: ("wait_start", "P1") in sp.events)
        self.assertEqual(sp.preempt_calls, [], "别房的 P1 不该打断 (锁不冲突)")
        sp.gate("P1").set()
        sp.gate("LOW").set()
        await self._wait_for(lambda: ("wait_end", "LOW") in sp.events)
        await q.stop()

    async def test_p1_does_not_preempt_p1(self):
        sp = _GateSpeaker()
        q = self._q(sp)
        q.enqueue("P1A", priority=PRIORITY_ALERT, room="ke_ting")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_for(lambda: ("wait_start", "P1A") in sp.events)
        q.enqueue("P1B", priority=PRIORITY_ALERT, room="ke_ting")
        await asyncio.sleep(0.05)
        self.assertEqual(sp.preempt_calls, [], "P1 不能打断 P1")
        self.assertEqual(q.status()["dropped"]["interrupted"], 0)
        sp.gate("P1A").set()
        await self._wait_for(lambda: ("wait_start", "P1B") in sp.events)
        sp.gate("P1B").set()
        await self._wait_for(lambda: ("wait_end", "P1B") in sp.events)
        await q.stop()

    async def test_lower_priority_does_not_preempt(self):
        sp = _GateSpeaker()
        q = self._q(sp)
        q.enqueue("LOW", priority=3, room="ke_ting")
        q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
        await self._wait_for(lambda: ("wait_start", "LOW") in sp.events)
        q.enqueue("P2", priority=2, room="ke_ting")
        await asyncio.sleep(0.05)
        self.assertEqual(sp.preempt_calls, [])
        sp.gate("LOW").set()
        await self._wait_for(lambda: ("wait_start", "P2") in sp.events)
        sp.gate("P2").set()
        await self._wait_for(lambda: ("wait_end", "P2") in sp.events)
        await q.stop()


class PriorityOrderTest(unittest.TestCase):
    def test_band_order_p1_p2_then_fifo(self):
        q = TTSQueue(speaker=None)
        q.enqueue("n1", priority=3)
        q.enqueue("n2", priority=3)
        q.enqueue("h1", priority=2)
        q.enqueue("a1", priority=1)
        self.assertEqual([it.text for it in q.items()], ["a1", "h1", "n1", "n2"])


class AdapterPreemptTest(unittest.IsolatedAsyncioTestCase):
    async def test_preempt_stops_every_resolved_device(self):
        from butler.tts.adapter import TTSManagerSpeaker

        class _HA:
            def __init__(self):
                self.stopped = []

            async def stop_xiaomi_playback(self, uid):
                self.stopped.append(uid)
                return {"code": 0}

        class _M:
            def __init__(self):
                self.ha = _HA()

        m = _M()
        sp = TTSManagerSpeaker(m)
        item = TTSItem(text="被打断的", room="ke_ting")
        item._resolved_device_ids = ["u1", "u2"]
        await sp.preempt(item)
        self.assertEqual(m.ha.stopped, ["u1", "u2"])


if __name__ == "__main__":
    unittest.main()
