"""AF 主动询问「唤醒提示音时机优化」（方案 A·完成信号驱动）· 判据件（E0–E7）。

现场（2026-11-24 03:01 主卧真触发，NAS 日志）：问句实际 2.23 秒就播完
（`stop@end pos=2129 dev_dur=2232`），但 `_arm_wake` ①段盲等 `字数×0.32+1.5≈5.0s`
⇒ 问句结束到「叮」之间约 **2.0 秒死寂**。

改造：①段改轮询念题设备的 `media_player` 状态（`state!=playing` 或 `pos>=dur-0.5` 即播完），
三道保险——floor 1.0s／cap＝旧等待上限／探测不可用回退固定等待（逐字等价）。
⛔ 四段顺序不变：等问句播完 → 播叮 → 等叮播完 → 按压。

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
    AfAskManager,
    _Ask,
)

REPO = pathlib.Path(__file__).resolve().parents[1]
CAP_SPEAK_EST = 5.0          # `_est_speak_secs` 桩值：cap = 5.0 + 1.5 = 6.5s（与改造前等值）


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t0 = float(t)
        self.t = float(t)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def rel(self) -> float:
        return self.t - self.t0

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
        return CAP_SPEAK_EST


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
    """`states`：entity → callable(clock) → HA 状态字典；缺省视作读不到（None）。

    `progress`：小爱云端播放进度桩（aid → callable(clock) → (pos_ms, dur_ms, status)）；
    给了它且 settings 里带齐小爱直连令牌时才走云端腿（真实环境同形）。
    """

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

    async def play_xiaomi_url_once(self, device_id, url, method="url"):
        self.calls.append({"kind": "play_xiaomi_url_once", "aid": device_id, "url": url,
                           "method": method, "t": self.clock.now()})
        return {"code": 0}

    def schedule_xiaomi_stop(self, device_id, audio_secs):
        self.calls.append({"kind": "schedule_xiaomi_stop", "aid": device_id, "secs": audio_secs})

    async def schedule_media_stop(self, entity_id, audio_secs):
        self.calls.append({"kind": "schedule_media_stop", "entity": entity_id})

    async def call_service(self, domain, service, data=None):
        self.calls.append({"kind": "call_service", "domain": domain, "service": service,
                           "data": data or {}, "t": self.clock.now()})
        return "ok"


def _playing_until(clock, end_rel: float, dur: float = 30.0, *, advance_pos: bool = True):
    """相对 `clock.t0` 的 end_rel 之前＝playing，之后＝idle。

    `dur` 默认给大（30s）⇒ 位置判据 `pos>=dur-0.5` 不会先触发，用来单独验「状态变化」这条。
    """

    def fn(c):
        rel = c.now() - clock.t0
        pos = min(max(rel, 0.0), dur) if advance_pos else 0.0
        if rel < end_rel:
            return {"state": "playing", "attributes": {"media_position": pos, "media_duration": dur}}
        return {"state": "idle", "attributes": {"media_position": pos, "media_duration": dur}}

    return fn


def _settings_ns(tts_dir="", **over):
    d = {"tts_dir": tts_dir, "base_url": "http://127.0.0.1:8095",
         "xiaomi_service_token": "", "xiaomi_user_id": ""}
    d.update(over)
    return types.SimpleNamespace(**d)


def _xiaomi_progress(clock, playing_end_rel: float, dur_ms: float = 6000.0):
    """模拟云端播放器：先 idle/读不到，再 playing（pos 前进），playing_end 之后 status=2。"""

    def fn(c):
        rel = c.now() - clock.t0
        if rel < 1.0:
            return (0, 0, None)          # 还没开始播：真实环境就是这样
        pos = min(rel * 1000.0, dur_ms)
        if rel < playing_end_rel:
            return (int(pos), int(dur_ms), 1)
        return (int(dur_ms), int(dur_ms), 2)

    return fn


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = _Clock()
        self.ha = _HA(self.clock)
        self.rt = types.SimpleNamespace(dialog=_Dialog(), roles=_Roles(), mqtt=None,
                                        devices=_Devices([_Dev()]), ha=self.ha)
        self.mgr = AfAskManager(self.rt, clock=self.clock.now, sleep=self.clock.sleep)
        self.mgr._speak_secs = lambda prompt, dialog=None: CAP_SPEAK_EST
        self._saved_settings = af_ask._settings
        self.addCleanup(self._restore)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pathlib.Path(self.tmp.name, af_ask.WAKE_DING_NAME).write_bytes(b"fake-mp3")
        af_ask._settings = lambda: _settings_ns(self.tmp.name)

    def _restore(self):
        af_ask._settings = self._saved_settings

    def _ask(self):
        return _Ask(ask_id="ask_t", room="主卧室", room_key="zhu_wo_shi",
                    prompt="要打开主卧室净化器吗？", deadline=self.clock.now() + 60)

    def _spoken(self, *ids):
        return {"spoken": True, "devices": [{"device": i, "ok": True} for i in ids]}

    def _t(self, kind):
        rows = [c for c in self.ha.calls if c["kind"] == kind]
        return [c["t"] - self.clock.t0 for c in rows]

    def _ding_times(self):
        """叮的播放时刻（两条腿都算：HA media_player 或小爱云端直连）。"""
        kinds = ("tts_play_url", "play_xiaomi_url_once")
        return [c["t"] - self.clock.t0 for c in self.ha.calls if c["kind"] in kinds]

    def _press_t(self):
        rows = [c for c in self.ha.calls
                if c.get("kind") == "call_service" and c.get("service") == "press"]
        return [c["t"] - self.clock.t0 for c in rows]


class E0_源码形状(_Base):
    def test_e0_probe_uses_injected_clock_only(self):
        """轮询里⛔ 直接 time.monotonic()/asyncio.sleep（否则 D4 那类桩时钟判据形同虚设）。"""
        src = pathlib.Path(af_ask.__file__).read_text(encoding="utf-8")
        body = src[src.index("async def _wait_prompt_finished"):
                   src.index("async def _play_wake_ding")]
        self.assertNotIn("time.monotonic", body)
        self.assertNotIn("asyncio.sleep", body)
        self.assertIn("self._sleep(", body)
        self.assertIn("self._clock(", body)

    def test_e0_keeps_legacy_fallback_literal(self):
        """回退路径必须仍是改造前那个表达式（逐字等价）。"""
        src = pathlib.Path(af_ask.__file__).read_text(encoding="utf-8")
        arm = src[src.index("async def _arm_wake"):src.index("def _wake_targets")]
        self.assertIn("await self._sleep(min(delay, max(0.0, remaining - 1.0)))", arm)


class E1_提前性(_Base):
    async def test_e1_ding_fires_right_after_idle_not_two_seconds_later(self):
        """问句 T=3.0s 转 idle ⇒ 叮在 ≈T+0.2，⛔ T+2.0。"""
        self.ha.states = {"media_player.xiao_zw_play_control": _playing_until(self.clock, 3.0)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")
        self.assertEqual(len(ding), 1, "叮没播")
        self.assertGreaterEqual(ding[0], 3.0, "比问句播完还早（会打断问句）")
        self.assertLessEqual(ding[0], 3.0 + PROMPT_POLL_S + 0.21, f"叮来晚了：{ding[0]:.2f}s")
        self.assertLess(ding[0], 5.0, "还是按旧盲等来了（≈5.0s）")
        self.assertTrue(any("AF_ASK_WAKE_WAIT_COMPLETE" in ln for ln in cm.output), cm.output)
        self.assertFalse(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln for ln in cm.output), cm.output)

    async def test_e1b_position_rule_matches_stop_leg(self):
        """位置判据与停播腿同口径：pos ≥ dur−0.5 即视为播完（⛔ 等 state 变 idle）。"""
        self.ha.states = {"media_player.xiao_zw_play_control":
                          _playing_until(self.clock, 999.0, dur=3.0)}
        await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")[0]
        self.assertGreaterEqual(ding, 3.0 - 0.5, f"早于停播腿口径：{ding:.2f}s")
        self.assertLessEqual(ding, 3.0 - 0.5 + PROMPT_POLL_S + 0.21, f"没按位置判据提前：{ding:.2f}s")


class E2_floor与假完成(_Base):
    async def test_e2_idle_before_floor_must_not_fire_early(self):
        """起始即 idle（陈旧空态）⇒ 不得在 floor 之前放音；没证据说播完就一直等到 cap。"""
        self.ha.states = {"media_player.xiao_zw_play_control": _playing_until(self.clock, 0.0)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")[0]
        self.assertGreaterEqual(ding, PROMPT_IDLE_FLOOR_S, f"floor 失效：{ding:.2f}s 就放音")
        self.assertAlmostEqual(ding, CAP_SPEAK_EST + 1.5, places=2,
                               msg=f"没见到播放却提前放音（假完成）：{ding:.2f}s")
        joined = " ".join(cm.output)
        self.assertTrue(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln and "上限" in ln for ln in cm.output), cm.output)
        self.assertNotIn("AF_ASK_WAKE_WAIT_COMPLETE", joined)

    async def test_e2b_production_shape_stop_without_position_is_not_finished(self):
        """2026-12-07 现场形状回归：HA 报 `state=Stop` 且 pos/dur 为 None ⇒ **绝不算播完**。

        上一版就是在这里 1.0s 后判「播完」，用「叮」REPLACE_ALL 打断 5.71s 的问句。
        """
        self.ha.states = {"media_player.xiao_zw_play_control":
                          lambda c: {"state": "Stop", "attributes": {}}}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")[0]
        self.assertGreater(ding, 2.0, f"还是 1 秒就放音＝残句必被打断：{ding:.2f}s")
        self.assertAlmostEqual(ding, CAP_SPEAK_EST + 1.5, places=2, msg=f"应等到 cap：{ding:.2f}s")
        self.assertNotIn("AF_ASK_WAKE_WAIT_COMPLETE", " ".join(cm.output))


class E3_cap(_Base):
    async def test_e3_probe_unavailable_waits_exactly_the_old_cap(self):
        """探测一直读不到 ⇒ 等待 ≤ 旧 cap（5.0+1.5），且与改造前等值（⛔ 更晚）。"""
        # states 留空 ⇒ get_state 永远 None
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")[0]
        cap = CAP_SPEAK_EST + 1.5
        self.assertLessEqual(ding, cap + 0.01, f"晚放了：{ding:.2f}s > cap {cap}s")
        self.assertGreaterEqual(ding, cap - 0.01, f"等待与改造前不等值：{ding:.2f}s vs {cap}s")
        self.assertTrue(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln and "上限" in ln for ln in cm.output), cm.output)


class E4_回退等价(_Base):
    async def test_e4a_no_player_entity_falls_back_to_fixed_wait(self):
        """无 ha_player_entity ⇒ 固定等待、零探测、与改造前逐字等价（6.5s），且点名原因。"""
        self.rt.devices = _Devices([_Dev(entity="")])
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        self.assertEqual([c for c in self.ha.calls if c["kind"] == "get_state"], [],
                         "没有播放实体还去探测＝白花 HA 请求")
        self.assertAlmostEqual(sum(self.clock.sleeps[:1]), CAP_SPEAK_EST + 1.5, places=2,
                               msg=f"回退等待不等价：{self.clock.sleeps[:3]}")
        self.assertTrue(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln and "播放实体" in ln for ln in cm.output), cm.output)

    async def test_e4b_get_state_missing_falls_back_to_fixed_wait(self):
        """HA 侧没有 get_state ⇒ 同样回退固定等待（⛔ 抛异常、⛔ 卡死）。"""
        self.rt.ha = types.SimpleNamespace(tts_play_url=self.ha.tts_play_url,
                                           schedule_media_stop=self.ha.schedule_media_stop,
                                           call_service=self.ha.call_service)
        self.mgr.rt = self.rt
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")[0]
        self.assertAlmostEqual(ding, CAP_SPEAK_EST + 1.5, places=2, msg=f"回退等待不等价：{ding:.2f}s")
        self.assertTrue(any("AF_ASK_WAKE_WAIT_FALLBACK" in ln and "播放进度" in ln for ln in cm.output), cm.output)


class E5_顺序不变(_Base):
    async def test_e5_ding_still_before_press(self):
        self.ha.states = {"media_player.xiao_zw_play_control": _playing_until(self.clock, 2.0)}
        await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = self._t("tts_play_url")[0]
        press = self._press_t()[0]
        self.assertLess(ding, press, "叮没在按压之前")
        self.assertGreaterEqual(press, ding + WAKE_DING_DURATION_S,
                                "按压早于叮播完（麦克风会拾到自己的叮）")


class E6_多设备取最后播完(_Base):
    async def test_e6_multi_device_waits_for_the_last_one(self):
        """一台 2.0s 播完、另一台 4.0s 播完 ⇒ 叮必须等 4.0s 那台（⛔ 2.2s 就插进去）。"""
        self.ha.states = {
            "media_player.a_play_control": _playing_until(self.clock, 2.0),
            "media_player.b_play_control": _playing_until(self.clock, 4.0),
        }
        self.rt.devices = _Devices([
            _Dev("dev_a", entity="media_player.a_play_control"),
            _Dev("dev_b", entity="media_player.b_play_control"),
        ])
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("dev_a", "dev_b"))
        ding = min(self._t("tts_play_url"))
        self.assertGreaterEqual(ding, 4.0, f"叮插进了还没播完那台的问句里：{ding:.2f}s")
        self.assertLessEqual(ding, 4.0 + PROMPT_POLL_S + 0.21, f"等过头：{ding:.2f}s")
        self.assertTrue(any("AF_ASK_WAKE_WAIT_COMPLETE" in ln for ln in cm.output), cm.output)


class E8_云端播放进度优先(_Base):
    async def test_e8_xiaomi_progress_drives_completion(self):
        """HA 报 `Stop`（上一版就在这里假完成），云端进度显示 3.0s 才停 ⇒ 叮必须等云端。"""
        self.ha.states = {"media_player.xiao_zw_play_control":
                          lambda c: {"state": "Stop", "attributes": {}}}
        self.ha.progress = {"aid_x": _xiaomi_progress(self.clock, 3.0)}
        af_ask._settings = lambda: _settings_ns(self.tmp.name, xiaomi_service_token="S",
                                               xiaomi_user_id="U")
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = min(self._ding_times())
        self.assertGreaterEqual(ding, 3.0, f"云端还在播就放音：{ding:.2f}s")
        self.assertLessEqual(ding, 3.0 + PROMPT_POLL_S + 0.25, f"云端停了还拖：{ding:.2f}s")
        self.assertLess(ding, 5.0, "退回了盲等（≈5.0s）")
        self.assertIn("'source': 'xiaomi'", " ".join(cm.output), "读数没标云端来源")

    async def test_e9_position_rule_ends_at_dur_minus_eps(self):
        """`pos >= dur − 500ms` 即算播完（与停播腿同口径），⛔ 干等 status 变 2。"""
        self.ha.progress = {"aid_x": _xiaomi_progress(self.clock, 99.0, dur_ms=6000.0)}
        af_ask._settings = lambda: _settings_ns(self.tmp.name, xiaomi_service_token="S",
                                               xiaomi_user_id="U")
        await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        ding = min(self._ding_times())
        self.assertGreaterEqual(ding, 5.5 - 0.01, f"没按位置判据、还没到尾巴就放音：{ding:.2f}s")
        self.assertLessEqual(ding, 5.5 + PROMPT_POLL_S + 0.25, f"位置判据没生效：{ding:.2f}s")


class E7_留痕不混用(_Base):
    async def test_e7_wait_markers_distinct_from_ding_markers(self):
        """等待留痕⛔ 与 `WAKE_DING_PLAYED`/`WAKE_UNSUPPORTED` 混用。"""
        self.ha.states = {"media_player.xiao_zw_play_control": _playing_until(self.clock, 1.5)}
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            await self.mgr._arm_wake(self._ask(), self._spoken("xiao_zw"))
        joined = "\n".join(cm.output)
        self.assertIn("AF_ASK_WAKE_WAIT_COMPLETE", joined)
        self.assertIn("AF_ASK_WAKE_DING_PLAYED", joined)
        for ln in cm.output:
            if "AF_ASK_WAKE_WAIT_" in ln:
                self.assertNotIn("AF_ASK_WAKE_DING_PLAYED", ln)
                self.assertNotIn("AF_ASK_WAKE_UNSUPPORTED", ln)


class E10_现场复现(_Base):
    """2026-12-07 主卧真触发复现：25 字问句 / 5.71s 音频，叮⛔ 早于尾巴。"""

    async def test_e10_25char_prompt_is_not_cut_by_ding(self):
        prompt = "昨天主卧净化器开了11 小时 21 分，要打开主卧室净化器吗？"
        self.assertGreaterEqual(len(prompt), 20, "现场是约 25 字的带时长问句")
        cap = len(prompt) * 0.32 + 1.5
        self.mgr._speak_secs = lambda p, dialog=None: len(p) * 0.32   # 生产口径
        self.ha.progress = {"aid_x": _xiaomi_progress(self.clock, 5.71, dur_ms=5710.0)}
        af_ask._settings = lambda: _settings_ns(self.tmp.name, xiaomi_service_token="S",
                                               xiaomi_user_id="U")
        with self.assertLogs("butler.bus.af_ask", level="INFO") as cm:
            ask = self._ask()
            ask.prompt = prompt          # 用现场那条 25 字问句算 cap（⛔ 用默认短句）
            await self.mgr._arm_wake(ask, self._spoken("xiao_zw"))
        ding = min(self._ding_times())
        self.assertGreater(ding, 2.0, f"1 秒就插叮＝残句必被打断（现场 1.07s）：{ding:.2f}s")
        self.assertGreaterEqual(ding, 5.71 - 0.5 - 0.01, f"音频没播完就插叮：{ding:.2f}s")
        self.assertLess(ding, cap, f"退化成盲等（cap={cap:.1f}s）：{ding:.2f}s")
        self.assertIn("AF_ASK_WAKE_WAIT_COMPLETE", " ".join(cm.output))

    async def test_e10b_long_prompt_warned_but_not_truncated(self):
        """长问句：超提醒阈值点名 `AF_ASK_PROMPT_LONG`，文本原样下发（⛔ 悄悄截断）。"""
        prompt = "主卧室" * 27          # 81 字 > 提醒阈值 60
        with self.assertLogs("butler.bus.af_ask", level="WARNING") as cm:
            ask = self.mgr._validate({"ask_id": "a_long", "room": "主卧室", "prompt": prompt,
                                      "timeout_remaining": 60})
        self.assertIsNotNone(ask)
        self.assertEqual(ask.prompt, prompt, "提醒阈值⛔ 当截断阈值")
        self.assertTrue(any("AF_ASK_PROMPT_LONG" in ln for ln in cm.output), cm.output)

    def test_e10c_hard_cap_is_max_prompt_len(self):
        """真正的硬上限只有 `MAX_PROMPT_LEN=500`（超长按它截断，属既有行为）。"""
        ask = self.mgr._validate({"ask_id": "a_max", "room": "主卧室",
                                  "prompt": "长" * 520, "timeout_remaining": 300})
        self.assertEqual(len(ask.prompt), af_ask.MAX_PROMPT_LEN)


if __name__ == "__main__":
    unittest.main()
