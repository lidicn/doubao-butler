"""W88 同设备 TTS 独占通道判据件（2026-12-29）。

病灶：`tts/playback_queue.py::_play_one` 派发后只 `sleep(self._gap=2.0)` 就取下一条；
111 字「谚语」要播 20–30 秒 ⇒ 2 秒后同设备的「欢迎段」用 play_xiaomi_url_once(music,
REPLACE_ALL) 顶掉正在播的谚语（watch 也被 cancel）—— 现场 `played ... (0.8s)` 即派发成功，
不是播完；谚语段没有 stop@end。

修法：`_play_one` 在派发后 `_wait_playback_done(device_id, est_sec)` —— 轮询
`ha.xiaomi_play_progress` 确认「见过 status==1 之后 status!=1」或 `pos>=dur-200` 才放行
同设备下一条；上界 est+5s；`BUTLER_TTS_PER_DEVICE_SERIAL=0` 可退回旧行为。
不同设备：PlaybackQueue 本来就是 per-device worker ⇒ 互不阻塞（不进这条等待）。
"""
from __future__ import annotations

import asyncio
import time
import types
import unittest

from butler.tts import playback_queue as pq


class FakeHA:
    """桩 HA：一个设备一次只播一条（dur_by_url 给时长）；状态按 time.monotonic 演。"""

    def __init__(self, dur_by_url=None):
        self.dur_by_url = dur_by_url or {}
        self.plays = []          # [(t, device_id, url)]
        self.stops = []          # [(t, device_id, est)]
        self._started = {}

    async def resolve_play_method(self, did):
        return "music"

    async def play_xiaomi_url_once(self, device_id, url, method="music"):
        self.plays.append((time.monotonic(), device_id, url))
        self._started[device_id] = (time.monotonic(), self.dur_by_url.get(url, 500) / 1000.0)
        return {"code": 0}

    def schedule_xiaomi_stop(self, device_id, est_sec):
        self.stops.append((time.monotonic(), device_id, est_sec))

    async def xiaomi_play_progress(self, device_id):
        st = self._started.get(device_id)
        if st is None:
            return (0, 0, None)
        t0, dur_s = st
        elapsed = time.monotonic() - t0
        if elapsed >= dur_s:
            return (int(dur_s * 1000), int(dur_s * 1000), 2)
        return (int(elapsed * 1000), int(dur_s * 1000), 1)


def _result(text="谚语", url="u1"):
    return types.SimpleNamespace(text=text, voice="v", public_url=url, duration_ms=0)


class PerDeviceSerialTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._poll = pq.PLAYBACK_WAIT_POLL_S
        pq.PLAYBACK_WAIT_POLL_S = 0.01        # 桩时钟加速
        self.addCleanup(self._restore_poll)

    def _restore_poll(self):
        pq.PLAYBACK_WAIT_POLL_S = self._poll

    async def test_second_item_waits_until_first_playback_ends(self):
        ha = FakeHA({"u1": 1500, "u2": 1500})
        q = pq.PlaybackQueue(ha, play_gap_s=0.01)
        await q.enqueue("devA", _result("一", "u1"), trace_id="t1")
        await asyncio.sleep(0.05)                 # 让第一条先派发
        await q.enqueue("devA", _result("二", "u2"), trace_id="t2")
        await asyncio.sleep(2.2)
        self.assertEqual(len(ha.plays), 2)
        t1, _, u1 = ha.plays[0]
        t2, _, u2 = ha.plays[1]
        self.assertEqual((u1, u2), ("u1", "u2"), "顺序必须＝入队顺序")
        self.assertGreaterEqual(t2 - t1, 1.2,
                                f"第二条在第一条播完前就派发了（抢占）：{t2 - t1:.2f}s < 1.2s")

    async def test_different_devices_run_in_parallel(self):
        ha = FakeHA({"ua": 400, "ub": 400})
        q = pq.PlaybackQueue(ha, play_gap_s=0.01)
        await q.enqueue("devA", _result("A", "ua"), trace_id="a")
        await q.enqueue("devB", _result("B", "ub"), trace_id="b")
        await asyncio.sleep(0.5)
        self.assertEqual(len(ha.plays), 2)
        gap = abs(ha.plays[1][0] - ha.plays[0][0])
        self.assertLess(gap, 0.25, f"不同设备被串行化了：{gap:.2f}s")

    async def test_fifo_order_preserved_for_same_device(self):
        ha = FakeHA({"u1": 120, "u2": 120, "u3": 120})
        q = pq.PlaybackQueue(ha, play_gap_s=0.01)
        for i in (1, 2, 3):
            await q.enqueue("devA", _result(str(i), f"u{i}"), trace_id=f"t{i}")
        await asyncio.sleep(2.0)
        self.assertEqual([p[2] for p in ha.plays], ["u1", "u2", "u3"])

    async def test_switch_off_falls_back_to_old_gap_behaviour(self):
        ha = FakeHA({"u1": 400, "u2": 400})
        q = pq.PlaybackQueue(ha, play_gap_s=0.01)
        q._per_device_serial = False
        await q.enqueue("devA", _result("一", "u1"), trace_id="t1")
        await asyncio.sleep(0.05)
        await q.enqueue("devA", _result("二", "u2"), trace_id="t2")
        await asyncio.sleep(0.15)
        self.assertEqual(len(ha.plays), 2, "关开关后应退回旧行为（不等播完就派发）")
        self.assertLess(ha.plays[1][0] - ha.plays[0][0], 0.2,
                        "负控：旧行为确实会抢（同一断言在新行为下应为红）")


if __name__ == "__main__":
    unittest.main()
