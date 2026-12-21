"""2026-12-21 早晚报「编造内容」修复判据件：room 走 HA area 注册表 + 只读数据硬规则 + 推测词闸门。

病灶（生产日志 + 现网读）：
- home_events.room 97.7 万行全空（`_infer_room` 只认老英文关键字 ROOM_MAP，现网 entity_id 是
  `sensor.xiaomi_cn_…`）⇒ `_build_report.top_rooms == ["未知"]`；
- 只有聚合数字（total_events/late_night_events=507）没有事实 ⇒ LLM 拿数字脑补
  （「估计是您熬夜了」「有人起夜」）；persona 的「熬夜/匆忙」被当成当日事实；
- 无推测词闸门（`_briefing_is_bad` 只挡脚手架/占位词）。
"""
from __future__ import annotations

import sqlite3
import time
import unittest
from unittest import mock

from butler.core import briefing
from butler.core.event_stream import EventStream, _build_area_map


class AreaMapTest(unittest.TestCase):
    def test_build_area_map_entity_then_device_area(self):
        areas = [{"area_id": "ke_ting", "name": "客厅"}, {"area_id": "wo_shi", "name": "卧室"}]
        devices = [{"id": "dev1", "area_id": "wo_shi"}, {"id": "dev2", "area_id": None}]
        entities = [
            {"entity_id": "light.a", "area_id": "ke_ting", "device_id": None},
            {"entity_id": "sensor.b", "area_id": None, "device_id": "dev1"},
            {"entity_id": "sensor.c", "area_id": None, "device_id": "dev2"},
        ]
        m = _build_area_map(areas, devices, entities)
        self.assertEqual(m.get("light.a"), "客厅")
        self.assertEqual(m.get("sensor.b"), "卧室")
        self.assertNotIn("sensor.c", m)

    def test_room_of_prefers_area_map_and_falls_back_keyword(self):
        es = EventStream(None)
        es._room_by_entity = {"sensor.xiaomi_cn_1_x": "卧室"}
        self.assertEqual(es._room_of("sensor.xiaomi_cn_1_x"), "卧室")
        self.assertEqual(es._room_of("light.living_room_lamp"), "客厅", "无 map 应回退旧关键字")


class ReportTest(unittest.TestCase):
    def _conn(self):
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE home_events (ts REAL, entity_id TEXT, state TEXT, room TEXT, event_type TEXT)")
        return c

    def test_top_rooms_drops_unknown_and_key_changes_have_state(self):
        c = self._conn()
        now = time.time()
        c.executemany("INSERT INTO home_events VALUES (?,?,?,?,?)", [
            (now - 5, "light.x1", "on", "客厅", "light"),
            (now - 4, "switch.x2", "on", "", "switch"),
            (now - 3, "light.x3", "off", "未知", "light"),
        ])
        c.commit()
        with mock.patch.object(briefing, "get_conn", return_value=c):
            rep = briefing._build_report()
        self.assertEqual(rep["top_rooms"], ["客厅"], "未知/空房间不应进 top_rooms")
        kc = rep["key_changes"][0]
        self.assertIn("state", kc, "key_changes 应带 state（人话事实）")
        self.assertEqual(kc["room"], "客厅")


class PromptHardRuleTest(unittest.TestCase):
    def _prompt(self, **kw):
        base = dict(persona="人格", report={"total_events": 10, "top_rooms": ["客厅"],
                                              "late_night_events": 3, "key_changes": []},
                    weather="晴 15°C", news=[], topic="", briefing_type="morning")
        base.update(kw)
        return briefing._build_prompt(**base)

    def test_hard_rule_present(self):
        p = self._prompt()
        self.assertIn("硬规则", p)
        self.assertIn("只许复述", p)
        self.assertIn("推测原因", p)
        self.assertIn("只是说话语气", p)


class SpeculationGateTest(unittest.TestCase):
    def test_speculation_words_are_bad(self):
        for t in ("大佬早，昨晚估计是您熬夜了。", "今天可能要下雨。", "大概是设备有点小毛病。",
                  "也许是有人起夜。", "或许他忘了。", "我猜测他忘了。"):
            self.assertTrue(briefing._briefing_is_bad(t), f"推测词没拦住：{t!r}")

    def test_real_morning_text_from_1221_is_bad(self):
        t = ("大佬早，今天外面晴，不过才7度左右，出门记得把外套拿上，风大别冻着。"
             "家里昨晚动静不小，从凌晨到一点多都有设备在活动，估计是您熬夜了？")
        self.assertTrue(briefing._briefing_is_bad(t), "12-21 实发文本应被判坏（含「估计」）")

    def test_normal_text_still_ok(self):
        t = "大佬早，今天晴到多云，白天 25 度左右。小凯和小艾的书包昨晚已经理好。"
        self.assertFalse(briefing._briefing_is_bad(t))

    def test_old_gate_would_pass_speculation_negative_control(self):
        old = (briefing.is_degenerate_content("大佬早，昨晚估计是您熬夜了。")
               or "失败" in "大佬早，昨晚估计是您熬夜了。"
               or any(tok in "大佬早，昨晚估计是您熬夜了。" for tok in
                      briefing._SCAFFOLD_TOKENS + briefing._PLACEHOLDER_TOKENS))
        self.assertFalse(old, "负控：旧闸门确实放过推测词")


if __name__ == "__main__":
    unittest.main()
