"""2026-12-31 W93：客厅只用右（xiao_living_right）—— devices 登记表 tts_room_primary 字段。

出资人 12-31 拍板「只用右（xiao_living_right）」；实现面选**登记表字段**（不改 enabled：
左台仍可按 device 定向被用）；只影响 TTS 队列适配器 `_player_entities` 的 room 扇出。
"""
from __future__ import annotations

import unittest

from butler.devices import Device
from butler.tts.adapter import TTSManagerSpeaker


class TtsRoomPrimaryFieldTest(unittest.TestCase):
    def test_device_field_roundtrip(self):
        d = Device(id="xiao_living_right", type="xiaomi", room="客厅", area_id="ke_ting",
                   ha_player_entity="media_player.x", tts_room_primary=True)
        back = Device.from_dict(d.to_dict())
        self.assertTrue(back.tts_room_primary, "to_dict/from_dict 必须带上 tts_room_primary")
        self.assertFalse(Device.from_dict({"id": "x", "type": "xiaomi"}).tts_room_primary)


class _Dev:
    def __init__(self, did, ent, primary=False, room="客厅"):
        self.id = did
        self.type = "xiaomi"
        self.room = room
        self.area_id = "ke_ting"
        self.ha_player_entity = ent
        self.ha_entity = ""
        self.enabled = True
        self.tts_room_primary = primary
        self.channel = ""

    def _canonical_room(self, r):
        return {"ke_ting": "客厅", "shu_fang": "书房"}.get(r, r)


class _Reg:
    def __init__(self, devs):
        self._d = devs

    def all(self):
        return self._d

    def _canonical_room(self, r):
        return {"ke_ting": "客厅", "shu_fang": "书房"}.get(r, r)


class RoomPrimarySelectionTest(unittest.TestCase):
    def setUp(self):
        self.left = _Dev("xiao_living", "media_player.l")
        self.right = _Dev("xiao_living_right", "media_player.r", primary=True)
        self.sp = TTSManagerSpeaker(object(), devices=_Reg([self.left, self.right]))

    def test_primary_only_is_selected(self):
        self.assertEqual(self.sp._player_entities("ke_ting"), ["media_player.r"])
        self.assertEqual(self.sp._player_entities("客厅"), ["media_player.r"])
        self.assertEqual(self.sp._player_entity("ke_ting"), "media_player.r")

    def test_no_primary_keeps_fanout_all(self):
        left = _Dev("xiao_living", "media_player.l")
        right = _Dev("xiao_living_right", "media_player.r")
        sp = TTSManagerSpeaker(object(), devices=_Reg([left, right]))
        self.assertEqual(sp._player_entities("ke_ting"), ["media_player.l", "media_player.r"])

    def test_other_room_unaffected(self):
        study = _Dev("xiao_study", "media_player.s", room="书房")
        sp = TTSManagerSpeaker(object(), devices=_Reg([self.left, self.right, study]))
        self.assertEqual(sp._player_entities("shu_fang"), ["media_player.s"])


if __name__ == "__main__":
    unittest.main()
