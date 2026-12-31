"""TTS Speaker 适配器：把新的 TTSQueue 接到现有的 TTSManager 上。

实现 TTSSpeaker 协议，让队列知道怎么播。
"""
from __future__ import annotations

import asyncio
from typing import Any

from butler.logging_setup import get_logger
from butler.tts.manager import TTSManager
from butler.tts.queue import TTSItem

logger = get_logger("butler.tts.adapter")

# 房间 → ha_player_entity 的**回退表**（第五轮 P0-8：devices.json 里 7 间房各有真音箱，
# 这张只认其中 3 间，`卧室`／`房间` 两键在登记表里根本不存在＝臆造）。真源＝设备登记表，
# 见 TTSManagerSpeaker._player_entity；本表只在登记表没命中时兜底。
ROOM_TO_PLAYER_ENTITY = {
    "书房": "media_player.xiaomi_x08a_1648_play_control",
    "客厅": "media_player.xiaomi_lx06_a137_play_control",
    "主卧室": "media_player.xiaomi_l17a_60b3_play_control",
    "卧室": "media_player.xiaomi_l06a_2dee_play_control",
    "房间": "media_player.xiaomi_l06a_42e5_play_control",
}


class TTSManagerSpeaker:
    """TTSSpeaker 协议实现：调 TTSManager 合成并播放。"""

    def __init__(self, manager: TTSManager, devices: Any = None):
        self.manager = manager
        # 房间→播放实体的真源＝设备登记表（devices.json，WebUI 可改）。没注入则取 runtime 上装配的
        # 那枚；启动期尚未装配（None）⇒ 走 ROOM_TO_PLAYER_ENTITY 回退，行为与改前一致。
        self.devices = devices

    def _registry(self) -> Any:
        if self.devices is not None:
            return self.devices
        from butler.runtime import get_runtime
        return get_runtime().devices

    def _player_entities(self, room: str) -> list:
        """room → 该房间**所有**可播 xiaomi 的 ha_player_entity（2026-12-29 语音队列 v2 扇出多台）。

        登记表（devices）为准、`_canonical_room` 归一；一条都没有才退硬编码表。
        """
        reg = self._registry()
        canonical = room
        if reg is not None:
            if hasattr(reg, "_canonical_room"):
                canonical = reg._canonical_room(room) or room
            devs = [dev for dev in reg.all()
                    if (dev.enabled and dev.type == "xiaomi" and dev.room == canonical
                        and dev.ha_player_entity)]
            if devs:
                # 2026-12-31 出资人「客厅只用右」：登记表里标了 tts_room_primary 的，同 room 只取它
                prim = [d for d in devs if getattr(d, "tts_room_primary", False)]
                if prim:
                    devs = prim
                return [dev.ha_player_entity for dev in devs]
        ent = ROOM_TO_PLAYER_ENTITY.get(canonical, "")
        return [ent] if ent else []

    def _player_entity(self, room: str) -> str:
        """先问登记表（enabled 的 xiaomi 且有 ha_player_entity，同房间取顺序里第一只），再退回硬编码表。

        DCD 20261104 T1/T5：入站 room 可能是 HA area_id（如 shu_fang），
        先经登记表边界归一到显示名再比对，双读旧中文名。
        """
        ents = self._player_entities(room)
        return ents[0] if ents else ""

    async def speak(self, item: TTSItem) -> bool:
        """播一条：合成 + 播放到指定设备。

        格14（R1 20260930）：这里是「队列 → 嘴」的唯一接缝，把 ``item.trace_id`` 交给
        ``TTSManager.speak`` 并声明 ``via="queue"``——``TTSItem.trace_id`` 从入队（tts/helper.py）
        到播报之间此前全仓 0 个读取点，投出去的一句话追不回是哪次唤醒／哪条问询播的。
        """
        if (getattr(item, "engine", "") or "") == "xiaomi":
            return await self._speak_xiaomi_native(item)
        device_id = item.device_id

        # 2026-12-12 AF-847：定向播报（登记表内部 id／HA entity_id）→ 设备 → ubus id。
        # 与下面 room 腿同一个换算（ha_player_entity → get_xiaoai_id），⛔ 另造第二条播放通道。
        if not device_id and item.device_ref:
            from butler.devices import find_device_by_ref
            dev, _code = find_device_by_ref(self._registry(), item.device_ref)
            if dev is None or not dev.enabled or not dev.ha_player_entity:
                logger.warning("TARGET_DEVICE_UNRESOLVED ref=%s（定向播报⛔ 回退 room）", item.device_ref)
                return False
            if self.manager.ha is None:
                logger.warning("TARGET_DEVICE_UNRESOLVED ref=%s（HA 未就绪）", item.device_ref)
                return False
            try:
                device_id = await self.manager.ha.get_xiaoai_id(dev.ha_player_entity)
            except Exception as e:
                logger.warning("get_xiaoai_id failed for %s: %s", dev.ha_player_entity, e)
                device_id = None
            if not device_id:
                logger.warning("TARGET_DEVICE_UNRESOLVED ref=%s entity=%s",
                               item.device_ref, dev.ha_player_entity)
                return False

        # room → ha_player_entity(s) → xiaoai_id(s)（2026-12-29 v2：room 扇出该房间**所有** xiaomi）
        if not device_id and item.room and self.manager.ha is not None:
            uids = []
            for player_entity in self._player_entities(item.room):
                try:
                    xiaoai_id = await self.manager.ha.get_xiaoai_id(player_entity)
                except Exception as e:
                    logger.warning("get_xiaoai_id failed for %s: %s", player_entity, e)
                    continue
                if xiaoai_id:
                    uids.append(xiaoai_id)
                    logger.debug("room '%s' -> %s -> xiaoai_id %s",
                                 item.room, player_entity, xiaoai_id)
                else:
                    logger.warning("get_xiaoai_id returned empty for %s", player_entity)
            if len(uids) > 1:
                return await self._speak_room_many(item, uids)
            if uids:
                device_id = uids[0]

        if not device_id:
            logger.warning("no device resolved for room '%s', skipping playback", item.room)
            # 协议（tts/queue.py TTSSpeaker）写明「必须返回 bool」；裸 return 是 None。
            # 唯一调用点 queue.py play_one 走 bool(...)，None 与 False 同值 ⇒ 行为不变。
            return False

        item._resolved_device_ids = [device_id]      # 2026-12-29 v2 房间锁：等播完要等谁
        try:
            await self.manager.speak(
                item.text,
                voice=item.voice,
                device_id=device_id,
                member=item.member,
                backend=item.backend,
                speed=item.speed,
                trace_id=item.trace_id,
                via="queue",
                # DCD 裁定②：ALERT 豁免要活着走到这张嘴——item.priority 在这条接缝上此前被丢掉。
                priority=item.priority,
            )
            return True
        except Exception as e:
            logger.warning("TTSQueue speaker failed: %s | %.30s", e, item.text)
            raise

    async def _speak_room_many(self, item: TTSItem, uids: list) -> bool:
        """room 扇出多台（2026-12-29 v2）：合成**一次** → 逐台 playback 队列 enqueue（同一 URL）。

        ⛔ 每台各合成一遍（nowvoice 一条 7–10s，N 台就是 N 倍）；⛔ 另造第二套通道（仍走
        `manager.queue` 的 per-device worker，拿到的是同一份 TTSResult）。
        """
        try:
            res = await self.manager.synthesize(
                item.text, member=item.member, voice=item.voice,
                backend=item.backend, speed=item.speed,
            )
        except Exception as e:
            logger.warning("TTSQueue room fanout synth failed: %s | %.30s", e, item.text)
            raise
        if res is None:
            return False
        logger.info("TTS_SPEAK via=queue trace=%s len=%d voice=%s backend=%s device=%s",
                    item.trace_id or "-", len(item.text or ""), item.voice or "-",
                    item.backend or "-", ",".join(uids))
        logger.info("TTS_ENGINE via=queue trace=%s engine=%s device=%s",
                    item.trace_id or "-", getattr(res, "provider", "-") or "-", ",".join(uids))
        item._resolved_device_ids = list(uids)      # 2026-12-29 v2 房间锁：等播完要等这一组
        ok_any = False
        for uid in uids:
            try:
                await self.manager.queue.enqueue(uid, res, trace_id=item.trace_id or "")
                ok_any = True
            except Exception as e:
                logger.warning("TTSQueue room fanout enqueue failed uid=%s: %s", uid, e)
        return ok_any

    def _notify_entities(self, room: str) -> list:
        """room → 该房间 enabled xiaomi 的 ha_entity（小爱原生 TTS，notify_message 用）。"""
        reg = self._registry()
        canonical = room
        if reg is not None:
            if hasattr(reg, "_canonical_room"):
                canonical = reg._canonical_room(room) or room
            out = [dev.ha_entity for dev in reg.all()
                   if (dev.enabled and dev.type == "xiaomi" and dev.room == canonical
                       and dev.ha_entity)]
            if out:
                return out
        return []

    async def _xiaomi_notify_entities(self, item: TTSItem) -> list:
        """engine=xiaomi 的目标 ha_entity 列表（device_ref > room > device_id 反查）。"""
        reg = self._registry()
        if item.device_ref:
            from butler.devices import find_device_by_ref
            dev, _code = find_device_by_ref(reg, item.device_ref) if reg is not None else (None, 0)
            if dev is not None and dev.enabled and dev.ha_entity:
                return [dev.ha_entity]
            return []
        if item.room:
            return self._notify_entities(item.room)
        if item.device_id and reg is not None and self.manager.ha is not None:
            for dev in reg.all():
                if not (dev.enabled and dev.type == "xiaomi" and dev.ha_player_entity):
                    continue
                try:
                    uid = await self.manager.ha.get_xiaoai_id(dev.ha_player_entity)
                except Exception:
                    uid = None
                if uid == item.device_id and dev.ha_entity:
                    return [dev.ha_entity]
        return []

    async def _speak_xiaomi_native(self, item: TTSItem) -> bool:
        """engine=xiaomi：小爱原生 TTS 即时播报（notify_message），⛔ 不走合成/播放队列。"""
        ha = getattr(self.manager, "ha", None)
        ents = await self._xiaomi_notify_entities(item)
        if ha is None or not ents:
            logger.warning("XIAOMI_TTS_UNRESOLVED trace=%s room=%s device=%s",
                           item.trace_id or "-", item.room or "-", item.device_id or "-")
            return False
        logger.info("TTS_SPEAK via=queue trace=%s len=%d voice=- backend=xiaomi device=%s",
                    item.trace_id or "-", len(item.text or ""), ",".join(ents))
        logger.info("TTS_ENGINE via=queue trace=%s engine=xiaomi device=%s",
                    item.trace_id or "-", ",".join(ents))
        any_ok = False
        for ent in ents:
            try:
                r = await ha.notify_message(item.text, ent)
                any_ok = any_ok or (r == "ok")
            except Exception as e:
                logger.warning("xiaomi native tts failed entity=%s: %s", ent, e)
        return any_ok

    async def wait_playback_done(self, item: TTSItem) -> None:
        """2026-12-29 v2 第二批 房间锁：等本条在设备播放队列里真播完，才把房间锁放掉。

        数据来源：PlaybackQueue.wait_idle(uid)（queue 为空且不在 _play_one 中才算完）。
        没有这个口（测试桩）就什么都不等，退回旧行为。
        """
        if getattr(item, "engine", "") == "xiaomi":
            # 小爱原生 TTS 没有进度口：按估时持锁（同 room 不插播），与 NR 的估时口径一致。
            await asyncio.sleep(max(0.0, (item.duration_ms or 0) / 1000.0))
            return
        queue = getattr(self.manager, "queue", None)
        wait_idle = getattr(queue, "wait_idle", None)
        if wait_idle is None:
            return
        uids = list(getattr(item, "_resolved_device_ids", ()) or ())
        if not uids:
            return
        timeout = max(10.0, (item.duration_ms or 0) / 1000.0 + 15.0)
        for uid in uids:
            try:
                done = await wait_idle(uid, timeout=timeout)
                if not done:
                    logger.warning("TTS_ROOM_LOCK_WAIT_TIMEOUT uid=%s job=%s",
                                   uid, item.job_id or "-")
            except Exception as e:
                logger.warning("wait_playback_done failed uid=%s: %s", uid, e)
                return

    async def preempt(self, item: TTSItem) -> None:
        """2026-12-29 v2 第三批 P1 打断：对该条在播的每个设备发 stop_xiaomi_playback 三连。"""
        ha = getattr(self.manager, "ha", None)
        stop = getattr(ha, "stop_xiaomi_playback", None)
        if stop is None:
            return
        for uid in list(getattr(item, "_resolved_device_ids", ()) or ()):
            try:
                await stop(uid)
            except Exception as e:
                logger.warning("TTS_PREEMPT stop failed uid=%s: %s", uid, e)

    async def stop(self, device_id: str | None = None) -> None:
        """停止播放（HA 层面）。"""
        if self.manager.ha is not None and device_id:
            try:
                await self.manager.ha.stop(device_id)
            except Exception as e:
                logger.warning("TTSQueue stop failed: %s", e)
