"""W35 叮时机抖动 · 怪态判读判据件（2026-12-12）。

现场三单怪态（AF-PM 取证）：
- `state:2 pos:0`（10:45，WAIT 6.05s）→ 零态：以前只能干等 cap ⇒ 拖长；
- `pos:2783 中途停`（12-11 22:41，WAIT 9.06s）→ 中途冻结：以前判据不认 ⇒ 拖长；
- `pos:292 刚起步`（01:38，6.29s）→ 刚起步：必须 ⛔ 判完。

目标：判定播完后再等 `WAKE_DING_GAP_S` 放叮，叮相对问句尾间隙稳定 0.5–2s；
零态/中途停靠「连续 N 次同形状」去抖确认；刚起步不得误判；真读不到时 cap 兜底。
"""
from __future__ import annotations

import pathlib
import tempfile
import types
import unittest

from butler.bus import af_ask
from butler.bus.af_ask import (
    PROMPT_POLL_S,
    WAKE_DING_GAP_S,
    AfAskManager,
    _Ask,
)

REPO = pathlib.Path(__file__).resolve().parents[1]
PROMPT = "昨天主卧净化器开了11 小时 21 分，要打开主卧室净化器吗？"
AUDIBLE_END = 5.6 - 0.8          # 停播腿在 dur-800ms 处停 ⇒ 听感上的问句尾


class _Clock:
    def __init__(self, t=1000.0):
        self.t0 = float(t); self.t = float(t); self.sleeps = []

    def now(self):
        return self.t

    async def sleep(self, secs):
        self.sleeps.append(float(secs)); self.t += max(0.0, float(secs))


class _Dev:
    def __init__(self, i="xiao_zw", ent="media_player.xiao_zw_play_control"):
        self.id = i; self.wake_button = "button.xiao_zw_wake_up"; self.ha_player_entity = ent


class _Devices:
    def __init__(self, devs):
        self._d = {d.id: d for d in devs}

    def get(self, i):
        return self._d.get(i)


class _HA:
    def __init__(self, clock, states=None, progress=None):
        self.clock = clock; self.states = states or {}; self.progress = progress or {}; self.calls = []

    async def get_state(self, e):
        self.calls.append({"kind": "get_state", "entity": e, "t": self.clock.now()})
        fn = self.states.get(e)
        return fn(self.clock) if fn else None

    async def get_xiaoai_id(self, e):
        return "aid_x" if self.progress else None

    async def xiaomi_play_progress(self, aid):
        self.calls.append({"kind": "progress", "aid": aid, "t": self.clock.now()})
        fn = self.progress.get(aid)
        return fn(self.clock) if fn else (0, 0, None)

    async def tts_play_url(self, url, e):
        self.calls.append({"kind": "tts_play_url", "url": url, "entity": e, "t": self.clock.now()})
        return "ok"

    async def schedule_media_stop(self, e, s):
        pass

    async def call_service(self, d, s, data=None):
        self.calls.append({"kind": "call_service", "service": s, "data": data or {}, "t": self.clock.now()})
        return "ok"

    async def play_xiaomi_url_once(self, aid, url, method="url"):
        self.calls.append({"kind": "play_xiaomi_url_once", "aid": aid, "url": url, "t": self.clock.now()})
        return {"code": 0}

    def schedule_xiaomi_stop(self, aid, s):
        pass


def _settings_ns(tts_dir):
    return types.SimpleNamespace(tts_dir=tts_dir, base_url="http://127.0.0.1:8095",
                                 xiaomi_service_token="S", xiaomi_user_id="U")


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = _Clock()
        self.ha = _HA(self.clock)
        self.rt = types.SimpleNamespace(dialog=None, roles=None, mqtt=None,
                                        devices=_Devices([_Dev()]), ha=self.ha)
        self.mgr = AfAskManager(self.rt, clock=self.clock.now, sleep=self.clock.sleep)
        self.mgr._speak_secs = lambda p, d=None: 5.0
        self._saved = af_ask._settings
        self.addCleanup(self._restore)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pathlib.Path(self.tmp.name, af_ask.WAKE_DING_NAME).write_bytes(b"x")
        af_ask._settings = lambda: _settings_ns(self.tmp.name)

    def _restore(self):
        af_ask._settings = self._saved

    def _ask(self):
        return _Ask(ask_id="ask_s", room="主卧室", room_key="zhu_wo_shi",
                    prompt=PROMPT, deadline=self.clock.now() + 60)

    def _spoken(self):
        return {"spoken": True, "devices": [{"device": "xiao_zw", "ok": True}]}

    def _ding(self):
        xs = [c["t"] - self.clock.t0 for c in self.ha.calls
              if c["kind"] in ("tts_play_url", "play_xiaomi_url_once")]
        return xs[0]

    def _cap(self):
        return self.mgr._wake_wait_cap(PROMPT, 60.0)


class OddZeroState(_Base):
    async def test_zero_state_has_no_evidence_so_cap_bounds_it(self):
        """`state:2 pos:0 dur 读不到`：无任何可信证据 ⇒ ⛔ 提前判完，交 cap（估时+1.2s）兜底。"""
        self.ha.states = {"media_player.xiao_zw_play_control":
                          lambda c: {"state": "Stop", "attributes": {}}}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken())
        ding = self._ding()
        est = self.mgr._prompt_dur_estimate(PROMPT)
        self.assertGreater(ding, 4.0, f"零态被当成播完、放早了：{ding:.2f}s")
        self.assertLessEqual(ding, est + 1.2 + 0.3, f"超 cap：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_FALLBACK", " ".join(cm.output))


class OddMidStop(_Base):
    async def test_mid_position_frozen_confirmed(self):
        """`pos:2783 中途停`：位置冻结连续 3 次 ⇒ 判完（⛔ 干等 cap 9s）。"""
        def prog(c):
            rel = c.now() - self.clock.t0
            if rel < 2.0:
                return (int(min(rel * 1000, 2783)), 5600, 1)
            return (2783, 5600, 2)
        self.ha.progress = {"aid_x": prog}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken())
        ding = self._ding()
        self.assertGreaterEqual(ding, 2.4, f"太早：{ding:.2f}s")
        self.assertLessEqual(ding, 4.5, f"冻结确认拖太久：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_COMPLETE", " ".join(cm.output))


class OddStartupPos(_Base):
    async def test_startup_position_not_finished(self):
        """`pos:292 刚起步` 冻结不动 ⇒ 不得判完，直到 cap。"""
        self.ha.progress = {"aid_x": lambda c: (292, 5600, 2)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken())
        ding = self._ding()
        # dur=5600 已知 ⇒ 动态 cap＝dur−0.8+1.0＝5.8s；刚起步不得提前判完，只能落到该兜底
        self.assertGreaterEqual(ding, 5.4, f"刚起步就判完：{ding:.2f}s")
        self.assertLessEqual(ding, 6.2, f"兜底拖太久：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_FALLBACK", " ".join(cm.output))


class NormalGapWindow(_Base):
    async def test_normal_completion_gap_in_window(self):
        """正常播完：叮落在问句尾后 0.5–2s（含刻意 GAP + 轮询步进）。"""
        def prog(c):
            rel = c.now() - self.clock.t0
            pos = min(rel * 1000, 5600)
            return (int(pos), 5600, 1 if rel < 5.6 else 2)
        self.ha.progress = {"aid_x": prog}
        await self.mgr._arm_wake(self._ask(), self._spoken())
        gap = self._ding() - AUDIBLE_END
        self.assertGreaterEqual(gap, 0.5 - 0.01, f"间隙过短（贴尾）：{gap:.2f}s")
        self.assertLessEqual(gap, 2.0 + PROMPT_POLL_S + 0.01, f"间隙过长：{gap:.2f}s")
        self.assertIn(round(WAKE_DING_GAP_S, 2), [round(x, 2) for x in self.clock.sleeps],
                      "判定播完后应再等 WAKE_DING_GAP_S 才放叮")


class CapBound(_Base):
    async def test_cap_bounded_by_estimate_plus_margin(self):
        """完全读不到 ⇒ cap＝估时−提前量+余量，且 ≤ 估时+2s（不晚放）。"""
        await self.mgr._arm_wake(self._ask(), self._spoken())
        ding = self._ding()
        est = self.mgr._prompt_dur_estimate(PROMPT)
        self.assertAlmostEqual(ding, self._cap(), places=1)
        self.assertLessEqual(self._cap(), est + 2.0 + 0.01, "cap 超出「估时+2s」")


if __name__ == "__main__":
    unittest.main()
