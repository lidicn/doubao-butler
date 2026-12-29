"""2026-12-29 语音队列 v2 第五批：全量 TTS 行为日志码 + 风暴熔断参数。"""
from __future__ import annotations

import asyncio
import time
import unittest

from butler.tts.queue import (
    REASON_DROPPED_STORM,
    TTSQueue,
    TTSQueueConfig,
)


def _noon(ts):
    return time.struct_time((2026, 12, 29, 12, 0, 0, 2, 363, -1))


class _Sp:
    async def speak(self, item):
        return True


class LogCodeTest(unittest.TestCase):
    def _q(self, **kw):
        return TTSQueue(speaker=_Sp(), config=TTSQueueConfig(**kw),
                        clock=lambda: 1_000_000.0, localtime=_noon)

    def test_enqueue_ok_log_code(self):
        q = self._q()
        with self.assertLogs("butler.tts.queue", level="INFO") as cap:
            q.enqueue("你好", priority=3, room="ke_ting", trace_id="tr-9")
        joined = "\n".join(cap.output)
        self.assertIn("TTS_ENQUEUE_OK", joined)
        self.assertIn("trace=tr-9", joined)

    def test_breaker_log_code(self):
        q = self._q(breaker_threshold=2, breaker_window_s=60.0, breaker_cooldown_s=5.0)
        with self.assertLogs("butler.tts.queue", level="WARNING") as cap:
            q._note_trigger(1_000_000.0, "playback")
            q._note_trigger(1_000_000.0, "playback")
        self.assertIn("TTS_BREAKER", "\n".join(cap.output))

    def test_overload_log_code(self):
        q = self._q(overload_threshold=2)
        with self.assertLogs("butler.tts.queue", level="WARNING") as cap:
            q.enqueue("a", priority=3)
            q.enqueue("b", priority=3)
        self.assertIn("TTS_OVERLOAD", "\n".join(cap.output))


class StormTest(unittest.TestCase):
    def _q(self, **kw):
        return TTSQueue(speaker=_Sp(), config=TTSQueueConfig(**kw),
                        clock=lambda: 1_000_000.0, localtime=_noon)

    def test_source_storm_breaker_and_p1_always_passes(self):
        q = self._q(storm_max_per_source=2, storm_window_s=60.0, storm_silence_s=120.0)
        self.assertTrue(q.enqueue("一", source="af").accepted)
        self.assertTrue(q.enqueue("二", source="af").accepted)
        with self.assertLogs("butler.tts.queue", level="WARNING") as cap:
            r = q.enqueue("三", source="af")
        self.assertFalse(r.accepted)
        self.assertEqual(r.reason, REASON_DROPPED_STORM)
        self.assertIn("TTS_STORM_BREAKER", "\n".join(cap.output))
        # P1 永远放行
        self.assertTrue(q.enqueue("告警", priority=1, source="af").accepted)
        # 别的 source 不受影响
        self.assertTrue(q.enqueue("别的", source="other").accepted)

    def test_room_storm_is_a_param(self):
        q = self._q(storm_max_per_room=1, storm_window_s=60.0, storm_room_silence_s=60.0)
        self.assertTrue(q.enqueue("一", room="ke_ting").accepted)
        r = q.enqueue("二", room="ke_ting")
        self.assertFalse(r.accepted)
        self.assertEqual(r.reason, REASON_DROPPED_STORM)

    def test_storm_off_by_default(self):
        q = self._q(overload_threshold=1000)
        for i in range(30):
            self.assertTrue(q.enqueue(f"m{i}", source="af", room="ke_ting").accepted)


class DispatchLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_and_played_done_log_codes(self):
        q = TTSQueue(speaker=_Sp(), config=TTSQueueConfig(),
                     clock=lambda: 1_000_000.0, localtime=_noon)
        with self.assertLogs("butler.tts.queue", level="INFO") as cap:
            q.enqueue("你好", priority=3, room="ke_ting")
            q.start(idle_sleep=0.005, idle_max_sleep=1.0, blocked_poll=0.05)
            await asyncio.sleep(0.05)
            await q.stop()
        joined = "\n".join(cap.output)
        self.assertIn("TTS_DISPATCH", joined)
        self.assertIn("TTS_PLAYED_DONE", joined)


if __name__ == "__main__":
    unittest.main()
