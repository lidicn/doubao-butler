"""AF-847：inbox `device` 定向播报判据件（2026-12-12）。

契约（W30/W32 与 AF-PM 定稿）：
- 字段 `device`（别名 `device_id`），值＝**HA entity_id 精确值**（如
  `media_player.xiaomi_lx06_a137_play_control`）或 DB 内部 id；AF 只透传不做解析。
- 命中则只播那一台；缺省维持 room 选第一台；**命中不到一律拒收点名码，⛔ 不回退 room**。
- `device_id`（ubus id）语义不动；新增 `device_ref` 由 adapter 解析。

跑法：`python -B -m unittest tests.test_inbox_device_target_20261212`
"""
from __future__ import annotations

import inspect
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from butler.bus import inbox as inbox_mod  # noqa: E402
from butler.devices import (  # noqa: E402
    DEVICE_REF_AMBIGUOUS,
    DEVICE_REF_EMPTY,
    DEVICE_REF_OK,
    DEVICE_REF_UNRESOLVED,
    Device,
    find_device_by_ref,
)
from butler.tts import queue as tts_queue  # noqa: E402
from butler.tts.adapter import TTSManagerSpeaker  # noqa: E402
from butler.tts.queue import TTSItem  # noqa: E402

LEFT_ENTITY = "media_player.xiaomi_lx06_a137_play_control"
RIGHT_ENTITY = "media_player.xiaomi_lx06_7709_play_control"
LEFT_UID = "ee023f02-left"
RIGHT_UID = "c4235d66-right"


def _left():
    return Device("xiao_living", "xiaomi", room="客厅", area_id="ke_ting", channel="left",
                  play_mode="tts_speak", ha_player_entity=LEFT_ENTITY,
                  ha_entity="notify.xiaomi_cn_266168894_lx06_execute_text_directive_a_5_5")


def _right():
    return Device("xiao_living_right", "xiaomi", room="客厅", area_id="ke_ting", channel="right",
                  play_mode="tts_speak", ha_player_entity=RIGHT_ENTITY,
                  ha_entity="notify.xiaomi_cn_266158096_lx06_execute_text_directive_a_5_5")


def _tv():
    return Device("tv_living", "tv", room="客厅", area_id="ke_ting", play_mode="notify_text")


def _disabled():
    return Device("xiao_off", "xiaomi", room="客厅", area_id="ke_ting",
                  ha_player_entity="media_player.xiao_off_play_control", enabled=False)


class _Reg:
    def __init__(self, devs):
        self._d = {d.id: d for d in devs}

    def all(self):
        return list(self._d.values())

    def get(self, dev_id):
        return self._d.get(dev_id)


def _reg():
    return _Reg([_left(), _right(), _tv(), _disabled()])


class FindDeviceByRefTest(unittest.TestCase):
    def test_internal_id(self):
        dev, code = find_device_by_ref(_reg(), "xiao_living")
        self.assertEqual((dev.id, code), ("xiao_living", DEVICE_REF_OK))

    def test_entity_id_exact(self):
        for ref in (LEFT_ENTITY, "notify.xiaomi_cn_266168894_lx06_execute_text_directive_a_5_5"):
            dev, code = find_device_by_ref(_reg(), ref)
            self.assertEqual((dev.id, code), ("xiao_living", DEVICE_REF_OK), ref)

    def test_unique_substring(self):
        dev, code = find_device_by_ref(_reg(), "a137")
        self.assertEqual((dev.id, code), ("xiao_living", DEVICE_REF_OK))

    def test_ambiguous_substring(self):
        dev, code = find_device_by_ref(_reg(), "lx06")
        self.assertIsNone(dev)
        self.assertEqual(code, DEVICE_REF_AMBIGUOUS)

    def test_unresolved_and_empty(self):
        self.assertEqual(find_device_by_ref(_reg(), "xiao_nope")[1], DEVICE_REF_UNRESOLVED)
        self.assertEqual(find_device_by_ref(_reg(), "   ")[1], DEVICE_REF_EMPTY)


class _RT:
    def __init__(self, reg):
        self.devices = reg


class InboxDeviceRoutingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rt = _RT(_reg())
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._settings_patch = mock.patch.object(
            inbox_mod, "get_settings", return_value=types.SimpleNamespace(data_dir=self.tmp.name))
        self._settings_patch.start()
        self.addCleanup(self._settings_patch.stop)
        self.gate = inbox_mod.InboxGate(self.rt)
        self.addCleanup(lambda: self.gate._conn and self.gate._conn.close())
        self.captured = []
        self._patch = mock.patch.object(
            inbox_mod, "enqueue_tts",
            side_effect=lambda text, **kw: (self.captured.append((text, kw)) or True),
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _payload(self, **over):
        d = {"trace_id": "t-dev-1", "text": "测试定向播报", "source": "selftest"}
        d.update(over)
        return d

    async def test_a_internal_id_routes_only_left(self):
        outcome, reason = await self.gate._dispatch("butler/inbox/speak", self._payload(device="xiao_living"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_ACCEPTED, reason)
        self.assertEqual(self.captured[0][1]["device_ref"], "xiao_living")
        self.assertEqual(self.captured[0][1]["room"], "", "定向时不应再按房间选")
        self.assertEqual(len(self.captured), 1)

    async def test_b_entity_id_exact(self):
        outcome, reason = await self.gate._dispatch(
            "butler/inbox/speak", self._payload(device=LEFT_ENTITY))
        self.assertEqual(outcome, inbox_mod.OUTCOME_ACCEPTED, reason)
        self.assertEqual(self.captured[0][1]["device_ref"], "xiao_living")

    async def test_c_unique_substring(self):
        outcome, _ = await self.gate._dispatch("butler/inbox/speak", self._payload(device="a137"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_ACCEPTED)
        self.assertEqual(self.captured[0][1]["device_ref"], "xiao_living")

    async def test_c2_alias_device_id(self):
        outcome, _ = await self.gate._dispatch("butler/inbox/speak", self._payload(device_id="xiao_living"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_ACCEPTED)
        self.assertEqual(self.captured[0][1]["device_ref"], "xiao_living")

    async def test_d_no_device_keeps_room_behaviour(self):
        outcome, reason = await self.gate._dispatch("butler/inbox/speak", self._payload(room="客厅"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_ACCEPTED, reason)
        self.assertEqual(self.captured[0][1]["device_ref"], "")
        self.assertEqual(self.captured[0][1]["room"], "客厅")

    async def test_e_unresolved_rejected_no_fallback(self):
        outcome, reason = await self.gate._dispatch("butler/inbox/speak", self._payload(device="xiao_nope"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_REJECTED)
        self.assertIn("DEVICE_UNRESOLVED", reason)
        self.assertEqual(self.captured, [], "解析失败还去播＝静默回退，禁止")

    async def test_f_ambiguous_rejected(self):
        outcome, reason = await self.gate._dispatch("butler/inbox/speak", self._payload(device="lx06"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_REJECTED)
        self.assertIn("DEVICE_AMBIGUOUS", reason)
        self.assertEqual(self.captured, [])

    async def test_g_disabled_rejected(self):
        outcome, reason = await self.gate._dispatch("butler/inbox/speak", self._payload(device="xiao_off"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_REJECTED)
        self.assertIn("DEVICE_DISABLED", reason)
        self.assertEqual(self.captured, [])

    async def test_h_not_playable_rejected(self):
        outcome, reason = await self.gate._dispatch("butler/inbox/speak", self._payload(device="tv_living"))
        self.assertEqual(outcome, inbox_mod.OUTCOME_REJECTED)
        self.assertIn("DEVICE_NOT_PLAYABLE", reason)
        self.assertEqual(self.captured, [])

    async def test_i_device_wins_over_room(self):
        """device 与 room 同给：device 优先，room 不生效。"""
        await self.gate._dispatch("butler/inbox/speak",
                                  self._payload(device="xiao_living_right", room="客厅"))
        self.assertEqual(self.captured[0][1]["device_ref"], "xiao_living_right")
        self.assertEqual(self.captured[0][1]["room"], "")


class _FakeHA:
    def __init__(self):
        self.asked = []

    async def get_xiaoai_id(self, entity):
        self.asked.append(entity)
        return {LEFT_ENTITY: LEFT_UID, RIGHT_ENTITY: RIGHT_UID}.get(entity)


class _FakePQueue:
    def __init__(self):
        self.enqueued = []

    async def enqueue(self, uid, res, trace_id=""):
        self.enqueued.append((uid, res, trace_id))
        return True


class _FakeManager:
    def __init__(self):
        self.ha = _FakeHA()
        self.spoken = []
        self.queue = _FakePQueue()
        self.synth_calls = 0

    async def synthesize(self, text, **kw):
        self.synth_calls += 1
        return types.SimpleNamespace(provider="fake")

    async def speak(self, text, **kw):
        self.spoken.append((text, kw))
        return types.SimpleNamespace(provider="fake")


class AdapterDeviceRefTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.mgr = _FakeManager()
        self.speaker = TTSManagerSpeaker(self.mgr, devices=_reg())

    async def test_a_device_ref_maps_to_xiaoai_id(self):
        ok = await self.speaker.speak(TTSItem(text="定向", device_ref="xiao_living"))
        self.assertTrue(ok)
        self.assertEqual(self.mgr.spoken[0][1]["device_id"], LEFT_UID)
        self.assertEqual(len(self.mgr.spoken), 1)

    async def test_b_device_ref_entity(self):
        ok = await self.speaker.speak(TTSItem(text="定向", device_ref=RIGHT_ENTITY))
        self.assertTrue(ok)
        self.assertEqual(self.mgr.spoken[0][1]["device_id"], RIGHT_UID)

    async def test_negative_bad_ref_no_play(self):
        ok = await self.speaker.speak(TTSItem(text="定向", device_ref="xiao_nope"))
        self.assertFalse(ok)
        self.assertEqual(self.mgr.spoken, [], "⛔ 回退 room 去播")

    async def test_room_path_fans_out_all_devices(self):
        """2026-12-29 v2：room 腿改为扇出该房间所有 xiaomi（不再是只有第一台）。"""
        ok = await self.speaker.speak(TTSItem(text="房间", room="客厅"))
        self.assertTrue(ok)
        self.assertEqual([u for u, _, _ in self.mgr.queue.enqueued], [LEFT_UID, RIGHT_UID])
        self.assertEqual(self.mgr.synth_calls, 1, "多台共用一次合成")

    async def test_device_id_semantics_untouched(self):
        """显式 device_id（ubus）仍直通，不经登记表。"""
        ok = await self.speaker.speak(TTSItem(text="直通", device_id="ubus-direct"))
        self.assertTrue(ok)
        self.assertEqual(self.mgr.spoken[0][1]["device_id"], "ubus-direct")
        self.assertEqual(self.mgr.ha.asked, [])


class QueuePlumbingTest(unittest.TestCase):
    def test_ttsitem_has_device_ref_and_key_order(self):
        it = TTSItem(text="x", device_id="ubus", device_ref="xiao_living")
        self.assertEqual(it.device_ref, "xiao_living")
        self.assertEqual(it.resolve_key(), "xiao_living", "device_ref 应先于 device_id 做串行键")
        it2 = TTSItem(text="x", device_id="ubus")
        self.assertEqual(it2.resolve_key(), "ubus")

    def test_enqueue_and_helper_accept_device_ref(self):
        self.assertIn("device_ref", inspect.signature(tts_queue.TTSQueue.enqueue).parameters)
        from butler.tts import helper
        self.assertIn("device_ref", inspect.signature(helper.enqueue_tts).parameters)


if __name__ == "__main__":
    unittest.main()
