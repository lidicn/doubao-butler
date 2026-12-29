"""§13.4 ADM 公共收件箱：butler/inbox/{speak,notify,tv}——任何仓投递事件，DB 异步过闸后播出/分发。

闸（fail-closed）：
  1. 载荷 schema 校验（按通道读字段，对齐契约 v2.0 §E）：trace_id 必填、长度受限，违规丢弃 + 审计；
  2. 每来源限流（滑动窗口，默认 10 条/分钟）；
  3. 每来源×通道冷却（同文本 60s 内不重复）；
  4. 每来源 speak 每日预算（默认 0＝不限；`BUTLER_INBOX_SPEAK_DAILY_LIMIT` 正整数＝每日上限。
     2026-11-04 按用户要求关闭 AF 主动发声的原 3 次/日上限）。

契约 v2.0 §E（唯一真源，码迁就契约）：
  - speak: {trace_id, ts, text, role?, priority?, expires_at?}  text≤500
  - notify: {trace_id, ts, title, body, channel?, priority?}     title≤80 body≤500
  - tv:     {trace_id, ts, content, duration_s?}                   content≤500
  - 无 source 字段；按通道读 text/title+body/content。

格12（H2 2026-09-30）：一次投件恰好落一行 `inbox_events`（通道/来源/trace/原文/结果/
原因）。此前"是哪句话"只存在于 docker logs，而日志窗只有 30 分钟 ⇒ 事后不可查。
新表 `DROP TABLE inbox_events` 即回滚，⛔ 动已落盘的 inbox_daily_usage。

夜间/静默时段由 TTSQueue 自身负责（quiet window），本模块不重复实现。

偏差记录：adm/* 状态的离线语义由「60s retained 心跳 + 优雅停机写 offline」承载；
paho 单一 will 已被 PUB_STATUS 占用（既有 butler/status/state LWT 不动），无法对
adm 主题双写 LWT。已在 v2.5 交付记录标注，待 DCD 认可或换独立状态上报通道。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from collections import defaultdict, deque
from pathlib import Path

from butler.config import get_settings
from butler.devices import (
    DEVICE_REF_AMBIGUOUS,
    DEVICE_REF_OK,
    DEVICE_REF_UNRESOLVED,
    find_device_by_ref,
)
from butler.logging_setup import get_logger
from butler.notify.singleton import get_router as get_notify_router
from butler.param import soft_flag, soft_num
from butler.tts.helper import enqueue_tts
from homesdk.adm.errors import ADM_ERR_INTERNAL, ADM_ERR_PAYLOAD_INVALID

logger = get_logger("butler.bus.inbox")

CHANNELS = ("speak", "notify", "tv")
# 契约 v2.0 §E 长度约束
MAX_TEXT_LEN = 500       # speak.text / notify.body / tv.content
MAX_TITLE_LEN = 80       # notify.title
MAX_FIELD_LEN = 64
# source 不再是契约字段，但限流/预算仍需一个维度——用 trace_id 前缀的投递方标识
# 兼容旧投递方可能仍带 source 字段；无 source 时用 "unknown"
DEFAULT_SOURCE = "unknown"

# 格12：投件事件台账的取值域与留存口径
OUTCOME_ACCEPTED = "accepted"
OUTCOME_DROPPED = "dropped"
OUTCOME_REJECTED = "rejected"
OUTCOME_FAILED = "failed"
EVENT_TEXT_CAP = 500
EVENT_KEEP_DAYS_DEFAULT = 14
EVENT_PRUNE_INTERVAL_S = 3600.0


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _resolve_area_id(room, rt) -> str | None:
    """room 文本 → HA area_id（用登记表 area_id↔显示名喂 homesdk.areas）；解析不到返回 None。"""
    from butler.areas import resolve_room
    mapping: dict[str, str] = {}
    try:
        reg = getattr(rt, "devices", None) if rt is not None else None
        if reg is not None:
            mapping = {d.area_id: d.room for d in reg.all() if d.area_id and d.room}
    except Exception:  # pragma: no cover - 装配面
        mapping = {}
    return resolve_room(room, mapping) if mapping else resolve_room(room)


class InboxGate:
    """收件箱闸：校验 → 限流 → 冷却 → 预算 → 分发。"""

    def __init__(self, rt=None):
        self.rt = rt
        self._rate: dict[str, deque] = defaultdict(deque)
        self._cool: dict[tuple, float] = {}
        self._conn: sqlite3.Connection | None = None
        self._last_prune = 0.0
        self.record_errors = 0          # 格12：台账写失败必须可数，⛔ 静默

    # ── 配置（边界可配，默认符合 §13.4） ──
    @property
    def enabled(self) -> bool:
        return _env_flag("BUTLER_INBOX_ENABLED", True)

    @property
    def rate_per_min(self) -> int:
        return _env_int("BUTLER_INBOX_RATE_PER_MIN", 10)

    @property
    def cooldown_s(self) -> float:
        return float(_env_int("BUTLER_INBOX_COOLDOWN_S", 60))

    @property
    def speak_daily_limit(self) -> int:
        """每来源 speak 每日预算：`<=0`＝不限（关闭限额），正整数＝每日上限。

        默认 0（不限）——2026-11-04 按用户要求关闭 AF 主动发声每日 3 次上限；
        恢复限额时设 `BUTLER_INBOX_SPEAK_DAILY_LIMIT=3`（或其它正整数）即可。
        """
        return _env_int("BUTLER_INBOX_SPEAK_DAILY_LIMIT", 0)

    # ── 审计：sqlite 记账（speak 预算） ──
    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            s = get_settings()
            Path(s.data_dir).mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(Path(s.data_dir) / "inbox.db"), check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbox_daily_usage (
                    source TEXT NOT NULL,
                    date   TEXT NOT NULL,
                    count  INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (source, date)
                );
                CREATE TABLE IF NOT EXISTS inbox_events (
                    ts        REAL    NOT NULL,
                    day       TEXT    NOT NULL,
                    channel   TEXT    NOT NULL,
                    source    TEXT    NOT NULL,
                    trace_id  TEXT    NOT NULL,
                    outcome   TEXT    NOT NULL,
                    reason    TEXT    NOT NULL DEFAULT '',
                    text_len  INTEGER NOT NULL DEFAULT 0,
                    text_sha  TEXT    NOT NULL DEFAULT '',
                    text      TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_inbox_events_ts ON inbox_events(ts);
                CREATE INDEX IF NOT EXISTS idx_inbox_events_trace ON inbox_events(trace_id);
                """
            )
            self._conn = c
        return self._conn

    def close_conn(self) -> None:
        """批188·P1-11：实例级缓存连接的释放腿（关停钩子调用；⛔ 只关不清引用，否则重建腿拿不回）。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d")

    def budget_used(self, source: str) -> int:
        row = self._db().execute(
            "SELECT count FROM inbox_daily_usage WHERE source=? AND date=?",
            (source, self._today()),
        ).fetchone()
        return int(row[0]) if row else 0

    def budget_consume(self, source: str) -> int:
        c = self._db()
        c.execute(
            """INSERT INTO inbox_daily_usage (source, date, count) VALUES (?, ?, 1)
               ON CONFLICT(source, date) DO UPDATE SET count = count + 1""",
            (source, self._today()),
        )
        c.commit()
        return self.budget_used(source)

    # ── 格12：投件事件台账（一次投件恰好一行，含被拒的） ──
    @staticmethod
    def _peek(payload) -> tuple[str, str, str]:
        """尽量从原始载荷里抠出 source/trace/text——被 validate 拒掉的投件最需要留原文。
        契约 v2.0 无 source 字段，兼容旧投递方可能仍带 source；无则用 DEFAULT_SOURCE。
        文本按通道取：speak→text, notify→body, tv→content。"""
        if not isinstance(payload, dict):
            return DEFAULT_SOURCE, "", str(payload)
        source = str(payload.get("source", "") or DEFAULT_SOURCE)[:MAX_FIELD_LEN]
        trace = str(payload.get("trace_id", ""))[:MAX_FIELD_LEN]
        # 按通道优先级取文本（台账只需要一个可读的原文摘要）
        text = (str(payload.get("text", "")) or str(payload.get("body", ""))
                or str(payload.get("content", "")))
        return source, trace, text

    def _record(self, topic: str, payload, outcome: str, reason: str) -> None:
        channel = topic.rsplit("/", 1)[-1] if "/" in topic else topic
        source, trace, text = self._peek(payload)
        row = (time.time(), self._today(), channel[:MAX_FIELD_LEN], source, trace,
               outcome, reason[:200], len(text),
               hashlib.sha1(text.encode("utf-8")).hexdigest()[:12] if text else "",
               text[:EVENT_TEXT_CAP])
        try:
            c = self._db()
            c.execute(
                """INSERT INTO inbox_events
                   (ts, day, channel, source, trace_id, outcome, reason,
                    text_len, text_sha, text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", row)
            c.commit()
            self._prune_if_due(c)
        except Exception as e:
            # 台账写不进去⛔把分发打回（投件已处理完），但必须响：纪律 4。
            self.record_errors += 1
            logger.error("INBOX_EVENT_WRITE_FAILED channel=%s source=%s trace=%s "
                         "outcome=%s err=%s cumulative=%d",
                         channel, source, trace, outcome, e, self.record_errors)

    def _prune_if_due(self, c: sqlite3.Connection) -> None:
        """留存窗外的行按小时清一次（默认 14 天，0=不清）。无界堆积是另一种失真。"""
        days = _env_int("BUTLER_INBOX_EVENT_DAYS", EVENT_KEEP_DAYS_DEFAULT)
        if days <= 0:
            return
        now = time.time()
        if now - self._last_prune < EVENT_PRUNE_INTERVAL_S:
            return
        self._last_prune = now
        c.execute("DELETE FROM inbox_events WHERE ts < ?", (now - days * 86400.0,))
        c.commit()

    # ── 闸 ──
    def validate(self, payload, channel: str = "speak") -> tuple[bool, str, dict]:
        """契约 v2.0 §E：按通道读字段。
        speak:  {trace_id, ts, text, role?, priority?, expires_at?}  text≤500
        notify: {trace_id, ts, title, body, channel?, priority?}     title≤80 body≤500
        tv:     {trace_id, ts, content, duration_s?}                   content≤500
        trace_id 必填；无 source 字段（兼容旧投递方仍带 source，用于限流/预算维度）。"""
        if not isinstance(payload, dict):
            return False, "payload 非对象", {}
        trace = str(payload.get("trace_id", "")).strip()
        if not trace or len(trace) > MAX_FIELD_LEN:
            return False, "trace_id 缺失或超长", {}
        # source 非契约字段，但限流/预算需要维度——兼容旧投递方，无则 DEFAULT_SOURCE
        source = str(payload.get("source", "") or DEFAULT_SOURCE).strip()[:MAX_FIELD_LEN]
        priority = min(5, max(1, soft_num(payload.get("priority"), "priority", default=3)))
        room = str(payload.get("room", "")).strip()[:32]
        # 2026-12-12 AF-847：定向播报设备引用（`device`，别名 `device_id`）——内部 id / HA entity_id 精确值
        device = str(payload.get("device") or payload.get("device_id") or "").strip()[:MAX_FIELD_LEN]

        if channel == "speak":
            text = str(payload.get("text", "")).strip()
            if not text:
                return False, "speak.text 缺失", {}
            if len(text) > MAX_TEXT_LEN:
                return False, f"speak.text 超长({len(text)}>{MAX_TEXT_LEN})", {}
            return True, "", {
                "text": text, "source": source, "trace_id": trace,
                "title": "", "priority": priority, "room": room, "device": device,
                "engine": str(payload.get("engine", "") or "").strip()[:32],
                "override_quiet": soft_flag(payload.get("override_quiet"), "override_quiet", default=False),
            }
        if channel == "notify":
            title = str(payload.get("title", "")).strip()
            body = str(payload.get("body", "")).strip()
            if not title and not body:
                return False, "notify.title 和 body 均缺失", {}
            if len(title) > MAX_TITLE_LEN:
                return False, f"notify.title 超长({len(title)}>{MAX_TITLE_LEN})", {}
            if len(body) > MAX_TEXT_LEN:
                return False, f"notify.body 超长({len(body)}>{MAX_TEXT_LEN})", {}
            return True, "", {
                "text": body or title, "source": source, "trace_id": trace,
                "title": title, "priority": priority, "room": room,
                "override_quiet": soft_flag(payload.get("override_quiet"), "override_quiet", default=False),
            }
        if channel == "tv":
            content = str(payload.get("content", "")).strip()
            if not content:
                return False, "tv.content 缺失", {}
            if len(content) > MAX_TEXT_LEN:
                return False, f"tv.content 超长({len(content)}>{MAX_TEXT_LEN})", {}
            duration_s = payload.get("duration_s")
            return True, "", {
                "text": content, "source": source, "trace_id": trace,
                "title": "", "priority": priority, "room": room,
                "override_quiet": soft_flag(payload.get("override_quiet"), "override_quiet", default=False),
                "duration_s": duration_s,
            }
        return False, f"未知通道 {channel}", {}

    def rate_ok(self, source: str) -> bool:
        now = time.time()
        dq = self._rate[source]
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= self.rate_per_min:
            return False
        dq.append(now)
        return True

    def cool_ok(self, channel: str, source: str, text: str) -> bool:
        key = (channel, source, hashlib.sha1(text.encode("utf-8")).hexdigest()[:12])
        now = time.time()
        last = self._cool.get(key, 0.0)
        if now - last < self.cooldown_s:
            return False
        if len(self._cool) > 4096:
            for k in [k for k, v in self._cool.items() if now - v > self.cooldown_s * 10]:
                self._cool.pop(k, None)
        self._cool[key] = now
        return True

    # ── 分发 ──
    async def handle(self, topic: str, payload: dict) -> None:
        """格12：唯一记账点。`_dispatch` 的每个出口都带 (outcome, reason)，
        所以新增分支不可能悄悄漏掉台账——漏 return 就编译不过/返回 None 被测出。"""
        outcome, reason = await self._dispatch(topic, payload)
        self._record(topic, payload, outcome, reason)

    async def _dispatch(self, topic: str, payload: dict) -> tuple[str, str]:
        channel = topic.rsplit("/", 1)[-1]
        if channel not in CHANNELS:
            return OUTCOME_DROPPED, "未知通道"
        if not self.enabled:
            logger.info("%s inbox drop channel=%s reason=inbox_disabled", ADM_ERR_INTERNAL, channel)
            return OUTCOME_DROPPED, "收件箱已关闭"
        ok, why, note = self.validate(payload, channel)
        if not ok:
            logger.warning("%s inbox drop channel=%s reason=%s topic=%s", ADM_ERR_PAYLOAD_INVALID, channel, why, topic)
            return OUTCOME_DROPPED, why
        if not self.rate_ok(note["source"]):
            logger.warning("%s inbox drop channel=%s source=%s trace=%s reason=限流(%d/分钟)",
                           ADM_ERR_INTERNAL, channel, note["source"], note["trace_id"], self.rate_per_min)
            return OUTCOME_DROPPED, "限流(%d/分钟)" % self.rate_per_min
        if not self.cool_ok(channel, note["source"], note["text"]):
            logger.info("%s inbox drop channel=%s source=%s trace=%s reason=冷却中",
                        ADM_ERR_INTERNAL, channel, note["source"], note["trace_id"])
            return OUTCOME_DROPPED, "冷却中"

        if channel == "speak":
            limit = self.speak_daily_limit
            used = self.budget_used(note["source"])
            if limit > 0 and used >= limit:
                logger.warning("%s inbox drop channel=speak source=%s trace=%s reason=每日预算用尽(%d/%d)",
                               ADM_ERR_INTERNAL, note["source"], note["trace_id"], used, limit)
                return OUTCOME_DROPPED, "每日预算用尽(%d/%d)" % (used, limit)
            # DCD 20261104 §2.3 硬判据：解析不到 HA area_id 的 room ⇒ rejected（⛔ 静默 accepted；
            # 空 room 不在此列——空 room 是「不按房间过滤」的既有语义，见 DeviceRegistry.resolve）
            # 2026-12-12 AF-847：给了 `device` 就按 device 定向（device 优先于 room，与 /api/tts/speak 一致）；
            # 定向解析失败/禁用/不可播 **一律拒收并原样点名码**，⛔ 回退 room、⛔ 静默降级。
            room_raw = (note.get("room") or "").strip()
            device_raw = (note.get("device") or "").strip()
            target_id = ""
            if device_raw:
                dev, code = find_device_by_ref(getattr(self.rt, "devices", None), device_raw)
                if code != DEVICE_REF_OK or dev is None:
                    code_name = ("DEVICE_AMBIGUOUS" if code == DEVICE_REF_AMBIGUOUS
                                 else "DEVICE_UNRESOLVED")
                    logger.warning("%s %s channel=speak source=%s trace=%s ref=%r",
                                   ADM_ERR_PAYLOAD_INVALID, code_name,
                                   note["source"], note["trace_id"], device_raw)
                    return OUTCOME_REJECTED, "%s(device=%s)" % (code_name, device_raw)
                if not getattr(dev, "enabled", False):
                    logger.warning("%s DEVICE_DISABLED channel=speak source=%s trace=%s ref=%r",
                                   ADM_ERR_PAYLOAD_INVALID, note["source"], note["trace_id"], device_raw)
                    return OUTCOME_REJECTED, "DEVICE_DISABLED(device=%s)" % device_raw
                if getattr(dev, "type", "") != "xiaomi" or not getattr(dev, "ha_player_entity", ""):
                    logger.warning("%s DEVICE_NOT_PLAYABLE channel=speak source=%s trace=%s ref=%r",
                                   ADM_ERR_PAYLOAD_INVALID, note["source"], note["trace_id"], device_raw)
                    return OUTCOME_REJECTED, "DEVICE_NOT_PLAYABLE(device=%s)" % device_raw
                target_id = dev.id
            elif room_raw and _resolve_area_id(room_raw, self.rt) is None:
                logger.warning("%s AREA_UNRESOLVED channel=speak source=%s trace=%s room=%r",
                               ADM_ERR_PAYLOAD_INVALID, note["source"], note["trace_id"], room_raw)
                return OUTCOME_REJECTED, "room 无法解析到 HA area_id（%s）" % room_raw
            accepted = enqueue_tts(
                note["text"], priority=note["priority"],
                room="" if target_id else note["room"],
                device_ref=target_id,
                member=note["source"], override_quiet=note["override_quiet"],
                trace_id=note["trace_id"], engine=note.get("engine") or None,
                source=note["source"],
            )
            if accepted:
                today = self.budget_consume(note["source"])
                budget_note = ("budget=%d/%d" % (today, limit)) if limit > 0 else ("budget=%d/unlimited" % today)
                logger.info("INBOX_DONE channel=speak source=%s trace=%s %s",
                            note["source"], note["trace_id"], budget_note)
                return OUTCOME_ACCEPTED, budget_note
            logger.info("%s inbox drop channel=speak source=%s trace=%s reason=队列拒绝",
                        ADM_ERR_INTERNAL, note["source"], note["trace_id"])
            return OUTCOME_REJECTED, "队列拒绝"

        router = get_notify_router()
        if router is None:
            logger.warning("%s inbox drop channel=%s source=%s trace=%s reason=路由未初始化",
                           ADM_ERR_INTERNAL, channel, note["source"], note["trace_id"])
            return OUTCOME_DROPPED, "路由未初始化"
        try:
            if channel == "notify":
                res = await router.notify(
                    "bark", note["text"],
                    title=note["title"] or f"管家收件箱 · {note['source']}",
                    bark_kwargs={"group": note["source"]},
                )
                delivered = res.results.get("bark")
                okflag = bool(delivered and delivered.ok)
            else:  # tv：与 notify_routes 现行弹窗载荷同形
                payload_tv = {
                    "title": note["title"] or note["source"],
                    "content": note["text"],
                    "type": "info",
                    "duration": 8000,
                    "important": False,
                    "tts_url": "",
                    "tts_volume": 80,
                    "pause_media": False,
                    "avatar_url": "",
                }
                res = await router.notify("tv", note["text"], tv_payload=payload_tv)
                delivered = res.results.get("tv")
                okflag = bool(delivered and delivered.ok)
            logger.info("INBOX_DONE channel=%s source=%s trace=%s ok=%s",
                        channel, note["source"], note["trace_id"], okflag)
            if okflag:
                return OUTCOME_ACCEPTED, "下游 ok"
            return OUTCOME_FAILED, "下游 not ok"
        except Exception as e:
            logger.warning("%s inbox fail channel=%s source=%s trace=%s err=%s",
                           ADM_ERR_INTERNAL, channel, note["source"], note["trace_id"], e)
            return OUTCOME_FAILED, "分发异常 %s" % type(e).__name__
