"""AF 主动询问「唤醒提示音时机」判据件（E0–E10，2026-12-12 抖动修后口径）。

口径（W35）：
- ① 等问句播完＝轮询真实播放进度；`playing` 永不判完；`pos>=dur−500ms` 判完；
  `pos<1s` 不判完；位置连续 3 次同读数（±50ms）判「真停了」（覆盖中途停/读不到 dur）。
- cap＝`估时 − 起播提前量 + 1.2s`（估时 0.24s/字，>35 字 0.30/字−1.5）；夹在 [1.5, remaining−1]。
- 判定播完后再等 `WAKE_DING_GAP_S`（0.6s）才放叮 ⇒ 叮相对问句尾间隙 0.5–2s。
- 探测不可用（无实体/get_state）⇒ 回退旧固定等待（`_speak_secs+1.5`，逐字等价）。

跑法：`python -B -m unittest tests.test_af_ask_wake_ding_timing`
"""
from __future__ import annotations

import pathlib
import tempfile
import types
import unittest

from butler.bus import af_ask
from butler.bus.af_ask import (
    PROMPT_IDLE_FLOOR_S,
    PROMPT_POLL_S,
    WAKE_DING_DURATION_S,
    WAKE_DING_GAP_S,
    AfAskManager,
    _Ask,
)

REPO = pathlib.Path(__file__).resolve().parents[1]
PROMPT = "昨天主卧净化器开了11 小时 21 分，要打开主卧室净化器吗？"   # 现场那条（约 31 字）


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t0 = float(t)
        self.t = float(t)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, secs) -> None:
        self.sleeps.append(float(secs))
        self.t += max(0.0, float(secs))


class _Role:
    id = "butler"


class _Roles:
    def get(self, rid):
        return _Role() if rid == "butler" else None


class _Dialog:
    async def speak_as_role(self, role, text, room, member=""):
        return {"spoken": True, "devices": [{"device": "xiao_zw", "ok": True}]}

    @staticmethod
    def _est_speak_secs(text):
        return 5.0


class _Dev:
    def __init__(self, dev_id="xiao_zw", wake_button="button.xiao_zw_wake_up",
                 entity="media_player.xiao_zw_play_control"):
        self.id = dev_id
        self.wake_button = wake_button
        self.ha_player_entity = entity


class _Devices:
    def __init__(self, devs):
        self._d = {d.id: d for d in devs}

    def get(self, dev_id):
        return self._d.get(dev_id)


class _HA:
    """states：entity → callable(clock)->HA 状态；progress：aid → callable(clock)->(pos,dur,status)。"""

    def __init__(self, clock, states=None, progress=None):
        self.clock = clock
        self.states = states or {}
        self.progress = progress or {}
        self.calls = []

    async def get_state(self, entity_id):
        self.calls.append({"kind": "get_state", "entity": entity_id, "t": self.clock.now()})
        fn = self.states.get(entity_id)
        return fn(self.clock) if fn else None

    async def get_xiaoai_id(self, entity_id):
        self.calls.append({"kind": "get_xiaoai_id", "entity": entity_id})
        return "aid_x" if self.progress else None

    async def xiaomi_play_progress(self, device_id):
        self.calls.append({"kind": "xiaomi_play_progress", "aid": device_id, "t": self.clock.now()})
        fn = self.progress.get(device_id)
        return fn(self.clock) if fn else (0, 0, None)

    async def tts_play_url(self, url, entity_id):
        self.calls.append({"kind": "tts_play_url", "url": url, "entity": entity_id, "t": self.clock.now()})
        return "ok"

    async def schedule_media_stop(self, entity_id, audio_secs):
        self.calls.append({"kind": "schedule_media_stop", "entity": entity_id})

    async def call_service(self, domain, service, data=None):
        self.calls.append({"kind": "call_service", "domain": domain, "service": service,
                           "data": data or {}, "t": self.clock.now()})
        return "ok"

    async def play_xiaomi_url_once(self, device_id, url, method="url"):
        self.calls.append({"kind": "play_xiaomi_url_once", "aid": device_id, "url": url,
                           "method": method, "t": self.clock.now()})
        return {"code": 0}

    def schedule_xiaomi_stop(self, device_id, audio_secs):
        self.calls.append({"kind": "schedule_xiaomi_stop", "aid": device_id, "secs": audio_secs})


def _state_until(clock, end_rel: float, dur_ms: float = 30000.0):
    """end_rel 之前 playing（pos 前进），之后 idle（pos 冻结在播放到的位置）。"""

    def fn(c):
        rel = c.now() - clock.t0
        if rel < end_rel:
            return {"state": "playing",
                    "attributes": {"media_position": min(rel, dur_ms / 1000.0),
                                   "media_duration": dur_ms / 1000.0}}
        return {"state": "idle",
                "attributes": {"media_position": min(end_rel, dur_ms / 1000.0),
                               "media_duration": dur_ms / 1000.0}}

    return fn


def _xiaomi_progress(clock, playing_end_rel: float, dur_ms: float = 5600.0):
    def fn(c):
        rel = c.now() - clock.t0
        if rel < 1.0:
            return (0, 0, None)                      # 还没起播：真实环境形状
        pos = min(rel * 1000.0, dur_ms)
        if rel < playing_end_rel:
            return (int(pos), int(dur_ms), 1)
        return (int(min(playing_end_rel * 1000.0, dur_ms)), int(dur_ms), 2)

    return fn


def _settings_ns(tts_dir="", **over):
    d = {"tts_dir": tts_dir, "base_url": "http://127.0.0.1:8095",
         "xiaomi_service_token": "", "xiaomi_user_id": ""}
    d.update(over)
    return types.SimpleNamespace(**d)


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = _Clock()
        self.ha = _HA(self.clock)
        self.rt = types.SimpleNamespace(dialog=_Dialog(), roles=_Roles(), mqtt=None,
                                        devices=_Devices([_Dev()]), ha=self.ha)
        self.mgr = AfAskManager(self.rt, clock=self.clock.now, sleep=self.clock.sleep)
        self.mgr._speak_secs = lambda prompt, dialog=None: 5.0
        self._saved_settings = af_ask._settings
        self.addCleanup(self._restore)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pathlib.Path(self.tmp.name, af_ask.WAKE_DING_NAME).write_bytes(b"fake-mp3")
        af_ask._settings = lambda: _settings_ns(self.tmp.name)

    def _restore(self):
        af_ask._settings = self._saved_settings

    def _with_xiaomi(self):
        af_ask._settings = lambda: _settings_ns(self.tmp.name, xiaomi_service_token="S",
                                               xiaomi_user_id="U")

    def _ask(self, prompt=PROMPT):
        return _Ask(ask_id="ask_t", room="主卧室", room_key="zhu_wo_shi",
                    prompt=prompt, deadline=self.clock.now() + 60)

    def _spoken(self, *ids):
        return {"spoken": True, "devices": [{"device": i, "ok": True} for i in ids]}

    def _t(self, kind):
        return [c["t"] - self.clock.t0 for c in self.ha.calls if c["kind"] == kind]

    def _ding_times(self):
        return [c["t"] - self.clock.t0 for c in self.ha.calls
                if c["kind"] in ("tts_play_url", "play_xiaomi_url_once")]

    def _press_times(self):
        return [c["t"] - self.clock.t0 for c in self.ha.calls
                if c.get("kind") == "call_service" and c.get("service") == "press"]

    def _cap(self, prompt=PROMPT):
        return self.mgr._wake_wait_cap(prompt, 60.0)


class E0_源码形状(_Base):
    def test_e0_probe_uses_injected_clock_only(self):
        src = pathlib.Path(af_ask.__file__).read_text(encoding="utf-8")
        body = src[src.index("async def _wait_prompt_finished"):src.index("async def _play_wake_ding")]
        self.assertNotIn("time.monotonic", body)
        self.assertNotIn("asyncio.sleep", body)
        self.assertIn("self._sleep(", body)
        self.assertIn("self._clock(", body)

    def test_e0_keeps_legacy_fallback_literal(self):
        src = pathlib.Path(af_ask.__file__).read_text(encoding="utf-8")
        arm = src[src.index("async def _arm_wake"):src.index("def _wake_targets")]
        self.assertIn("await self._sleep(min(delay, max(0.0, remaining - 1.0)))", arm)


class E1_完成信号(_Base):
    async def test_e1_state_turns_idle_after_playback(self):
        self.ha.states = {"media_player.xiao_zw_play_control": _state_until(self.clock, 2.0, 2400.0)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreaterEqual(ding, 2.0, f"问句还在播就放叮：{ding:.2f}s")
        self.assertLessEqual(ding, self._cap() + 0.3, f"超过 cap：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_COMPLETE", " ".join(cm.output))

    async def test_e1b_position_rule_dur_minus_500ms(self):
        self.ha.states = {"media_player.xiao_zw_play_control": _state_until(self.clock, 999, 3000.0)}
        await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreaterEqual(ding, 3.0 - 0.5, f"早于 dur−500：{ding:.2f}s")
        self.assertLessEqual(ding, 3.0 - 0.5 + PROMPT_POLL_S + WAKE_DING_GAP_S + 0.6)


class E2_假完成防护(_Base):
    async def test_e2_idle_from_start_goes_to_cap(self):
        self.ha.states = {"media_player.xiao_zw_play_control": _state_until(self.clock, 0.0, 30000.0)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreaterEqual(ding, PROMPT_IDLE_FLOOR_S)
        self.assertAlmostEqual(ding, self._cap(), places=1, msg=f"应到 cap：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_FALLBACK", " ".join(cm.output))

    async def test_e2b_production_shape_stop_without_position_waits_to_cap(self):
        """`state:Stop pos/dur 读不到`（零态）：无证据 ⇒ ⛔ 1s 放音，等到 cap（估时+1.2s）。"""
        self.ha.states = {"media_player.xiao_zw_play_control": lambda c: {"state": "Stop", "attributes": {}}}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreater(ding, 2.0, f"1 秒就放音＝残句被打断：{ding:.2f}s")
        self.assertAlmostEqual(ding, self._cap(), places=1, msg=f"应到 cap：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_FALLBACK", " ".join(cm.output))


class E3_cap(_Base):
    async def test_e3_probe_unavailable_waits_cap(self):
        # states 留空 ⇒ get_state None
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertAlmostEqual(ding, self._cap(), places=1, msg=f"应到 cap：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_FALLBACK", " ".join(cm.output))


class E4_回退等价(_Base):
    async def test_e4a_no_player_entity_uses_fixed_wait(self):
        self.rt.devices = _Devices([_Dev(entity="")])
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        self.assertEqual([c for c in self.ha.calls if c["kind"] == "get_state"], [])
        self.assertAlmostEqual(sum(self.clock.sleeps[:1]), 5.0 + 1.5, places=2)
        self.assertTrue(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln and "播放实体" in ln for ln in cm.output))

    async def test_e4b_get_state_missing_uses_fixed_wait(self):
        self.rt.ha = types.SimpleNamespace(tts_play_url=self.ha.tts_play_url,
                                           schedule_media_stop=self.ha.schedule_media_stop,
                                           call_service=self.ha.call_service)
        self.mgr.rt = self.rt
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertAlmostEqual(ding, 5.0 + 1.5, places=2)
        self.assertTrue(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln and "播放进度" in ln for ln in cm.output))


class E5_顺序(_Base):
    async def test_e5_ding_before_press(self):
        self.ha.states = {"media_player.xiao_zw_play_control": _state_until(self.clock, 2.0, 2400.0)}
        await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        press = self._press_times()[0]
        self.assertLess(ding, press)
        self.assertGreaterEqual(press, ding + WAKE_DING_DURATION_S)


class E6_多设备(_Base):
    async def test_e6_waits_for_last_device(self):
        self.ha.states = {
            "media_player.a_play_control": _state_until(self.clock, 2.0, 2400.0),
            "media_player.b_play_control": _state_until(self.clock, 4.0, 4400.0),
        }
        self.rt.devices = _Devices([
            _Dev("dev_a", entity="media_player.a_play_control"),
            _Dev("dev_b", entity="media_player.b_play_control"),
        ])
        await self.mgr._arm_wake(self._ask(), self._spoken("dev_a", "dev_b"))
        ding = min(self._ding_times())
        self.assertGreaterEqual(ding, 3.5, f"叮插进还没播完那台：{ding:.2f}s")


class E7_留痕(_Base):
    async def test_e7_markers_distinct(self):
        self.ha.states = {"media_player.xiao_zw_play_control": _state_until(self.clock, 1.5, 2400.0)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        joined = "\n".join(cm.output)
        self.assertIn("AF_ASK_WAKE_WAIT_COMPLETE", joined)
        self.assertIn("AF_ASK_WAKE_DING_PLAYED", joined)
        for ln in cm.output:
            if "AF_ASK_WAKE_WAIT_" in ln:
                self.assertNotIn("AF_ASK_WAKE_DING_PLAYED", ln)


class E8_云端进度优先(_Base):
    async def test_e8_xiaomi_progress_drives_completion(self):
        self.ha.states = {"media_player.xiao_zw_play_control": lambda c: {"state": "Stop", "attributes": {}}}
        self.ha.progress = {"aid_x": _xiaomi_progress(self.clock, 5.0, 5600.0)}
        self._with_xiaomi()
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreaterEqual(ding, 5.0, f"云端还在播就放叮：{ding:.2f}s")
        self.assertLessEqual(ding, self._cap() + 0.3)
        self.assertIn("'source': 'xiaomi'", " ".join(cm.output))

    async def test_e9_position_rule_with_cloud(self):
        self.ha.progress = {"aid_x": _xiaomi_progress(self.clock, 999, 3000.0)}
        self._with_xiaomi()
        await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreaterEqual(ding, 2.5 - 0.01, f"没到尾巴：{ding:.2f}s")
        self.assertLessEqual(ding, 2.5 + PROMPT_POLL_S + WAKE_DING_GAP_S + 0.6)


class E10_现场复现(_Base):
    async def test_e10_25char_prompt_not_cut_and_cap_bounded(self):
        self.ha.progress = {"aid_x": _xiaomi_progress(self.clock, 5.71, 5710.0)}
        self._with_xiaomi()
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._ding_times()[0]
        self.assertGreater(ding, 2.0, f"1 秒就插叮：{ding:.2f}s")
        self.assertGreaterEqual(ding, 5.71 - 0.5 - 0.01, f"没播完就插叮：{ding:.2f}s")
        self.assertLessEqual(ding, self._cap() + 0.3, f"超过 cap：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_COMPLETE", " ".join(cm.output))

    async def test_e10b_long_prompt_warned_but_not_truncated(self):
        prompt = "主卧室" * 27
        with self.assertLogs("butler.bus.af_ask", level="WARNING") as cm:
            ask = self.mgr._validate({"ask_id": "a_long", "room": "主卧室",
                                      "prompt": prompt, "timeout_remaining": 60})
        self.assertEqual(ask.prompt, prompt)
        self.assertTrue(any("AF_ASK_PROMPT_LONG" in ln for ln in cm.output))

    def test_e10c_hard_cap_is_max_prompt_len(self):
        ask = self.mgr._validate({"ask_id": "a_max", "room": "主卧室",
                                  "prompt": "长" * 520, "timeout_remaining": 300})
        self.assertEqual(len(ask.prompt), af_ask.MAX_PROMPT_LEN)


if __name__ == "__main__":
    unittest.main()
